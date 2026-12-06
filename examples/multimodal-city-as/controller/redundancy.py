"""Opt-in reliability-driven redundant paths; never changes the default BFS policy.

Reliability is an explicitly labelled independent-path model, not a guarantee
for paths sharing infrastructure. No service/container autoscaling is implied.
"""
from __future__ import annotations

import argparse
from collections import deque
import importlib.util
import json
import math
from pathlib import Path
import time



def reliability(values):
    return 1 - math.prod(1 - value for value in values)


def paths(configs, observations, source, destination, limit=32):
    """Legacy bounded simple-path helper (not used by RedundancyController)."""
    queue = deque([(source, (), frozenset([source]))])
    found, expanded = [], 0
    while queue and len(found) < limit and expanded < 10000:
        current, steps, seen = queue.popleft()
        expanded += 1
        if current == destination:
            found.append(steps)
            continue
        if len(steps) >= 63:
            continue
        for leg_id, leg in sorted(configs[current]["legs"].items()):
            peer = leg["peer"]
            if peer not in seen and observations[current][leg_id]["status"] == "up":
                queue.append((peer, steps + ((current, leg_id),), seen | {peer}))
    return found


class RedundancyController:
    def __init__(self, configs, profile, transport=None, *, metrics=None, seed=0):
        spec = importlib.util.spec_from_file_location("redundancy_resilient", Path(__file__).with_name("resilient.py"))
        resilient = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(resilient)
        if transport is None:
            transport = resilient.request
        resilient.validate_configs(configs)
        self.configs, self.profile, self.transport = configs, profile, transport
        if set(profile) != {"source", "destination", "required_reliability", "min_paths", "max_paths", "metric_source", "leg_reliability"}:
            raise ValueError("invalid redundancy profile fields")
        source, destination = profile["source"], profile["destination"]
        if source not in configs or destination not in configs or source == destination:
            raise ValueError("invalid endpoint pair")
        if not isinstance(profile["metric_source"], str) or not profile["metric_source"].strip():
            raise ValueError("explicit metric_source required")
        if (type(profile["min_paths"]) is not int or type(profile["max_paths"]) is not int
                or not 1 <= profile["min_paths"] <= profile["max_paths"] <= 4):
            raise ValueError("path bounds must be integers in 1..4")
        self._probability(profile["required_reliability"])
        reliability_metrics = profile["leg_reliability"]
        if set(reliability_metrics) != set(configs):
            raise ValueError("metrics must cover every gateway")
        for name, config in configs.items():
            if set(reliability_metrics[name]) != set(config["legs"]):
                raise ValueError("metrics must cover every configured leg")
            for value in reliability_metrics[name].values():
                self._probability(value)
        spec = importlib.util.spec_from_file_location(
            "redundancy_candidates", Path(__file__).with_name("redundancy_candidates.py")
        )
        candidates = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(candidates)
        self.candidate_generator = candidates.CandidateGenerator(configs, metrics, seed)
        self.active, self.streak = (), 0
        self._initialized = False

    def installed_paths(self, policy):
        """Decode restart state against this topology; never trust wire node IDs alone."""
        if not isinstance(policy, list) or not 1 <= len(policy) <= self.profile["max_paths"]:
            raise ValueError("invalid installed path count")
        paths = []
        for wire_path in policy:
            if not isinstance(wire_path, list) or not 1 <= len(wire_path) <= 63:
                raise ValueError("invalid installed path length")
            current = self.profile["source"]
            seen, path = {current}, []
            for step in wire_path:
                if (not isinstance(step, dict) or set(step) != {"node", "leg"}
                        or type(step["node"]) is not int or not isinstance(step["leg"], str)
                        or step["leg"] not in self.configs[current]["legs"]):
                    raise ValueError("invalid installed policy step")
                peer = self.configs[current]["legs"][step["leg"]]["peer"]
                if step["node"] != self.configs[peer]["endpoint_id"] or peer in seen:
                    raise ValueError("installed policy topology mismatch or loop")
                path.append((current, step["leg"]))
                current = peer
                seen.add(peer)
            if current != self.profile["destination"] or tuple(path) in paths:
                raise ValueError("installed policy endpoint mismatch or duplicate")
            paths.append(tuple(path))
        return tuple(paths)

    @staticmethod
    def _probability(value):
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("reliability must be finite in [0,1]")

    def score(self, path):
        return math.prod(self.profile["leg_reliability"][node][leg] for node, leg in path)

    def wire(self, path):
        return [{"node": self.configs[self.configs[node]["legs"][leg]["peer"]]["endpoint_id"], "leg": leg}
                for node, leg in path]

    def reconcile(self):
        report = {"timestamp": time.time(), "applied": False,
                  "metric_source": self.profile["metric_source"],
                  "status": "error", "required_reliability": self.profile["required_reliability"],
                  "reliability_met": None,
                  "semantics": "independent-path reliability model; shared-risk correlation not measured"}
        try:
            observations = {name: self.transport(config, "probes") for name, config in self.configs.items()}
            for name, config in self.configs.items():
                if not isinstance(observations[name], dict) or any(not isinstance(observations[name].get(leg), dict)
                       or observations[name][leg].get("status") not in {"up", "down", "unknown", "unsupported"}
                       for leg in config["legs"]):
                    raise ValueError("incomplete probe observations")
            report["observations"] = observations
            p = self.profile
            source = self.configs[p["source"]]
            eid = str(self.configs[p["destination"]]["endpoint_id"])
            snapshot = self.transport(source, "redundancy")
            adopted = False
            if not self._initialized:
                installed = snapshot["policies"].get(eid)
                if installed is not None:
                    self.active = self.installed_paths(installed)
                    adopted = True
                self.streak = 0
                self._initialized = True
            report["adopted_installed_policy"] = adopted
            candidates, analysis = self.candidate_generator.generate(
                observations, p["source"], p["destination"]
            )
            report["candidate_analysis"] = analysis
            desired = [
                path for path in self.active
                if all(observations[node][leg]["status"] == "up" for node, leg in path)
            ]
            action = "hold"
            # Repair failed paths without representing failed legs as healthy.
            target = max(p["min_paths"], len(self.active))
            def choose():
                available = [path for path in candidates if path not in desired]
                used = {(node, leg) for path in desired for node, leg in path}
                modes = {self.configs[node]["legs"][leg]["modality"] for path in desired for node, leg in path}
                return min(available, key=lambda path: (
                    sum(step in used for step in path),
                    -len({self.configs[n]["legs"][l]["modality"] for n, l in path} - modes),
                    -self.score(path), len(path), path)) if available else None
            while len(desired) < target:
                candidate = choose()
                if candidate is None:
                    break
                desired.append(candidate)
                action = "initialize" if not self.active else "repair"
            if not desired:
                report.update(status="no_path", reliability_met=False,
                              modeled_reliability=0.0, path_count=0,
                              min_paths_met=False, policy_retained=True)
                raise ValueError("no healthy path; existing policy retained")
            repaired = tuple(desired) != self.active
            current_r = reliability([self.score(path) for path in desired])
            next_streak = 0
            if current_r < p["required_reliability"] and len(desired) < p["max_paths"]:
                candidate = choose()
                if candidate is not None:
                    desired.append(candidate)
                    action = "grow"
            elif current_r >= p["required_reliability"] and not repaired and not adopted and len(desired) > p["min_paths"]:
                weakest = min(desired, key=lambda path: (self.score(path), path))
                reduced = list(desired)
                reduced.remove(weakest)
                if reliability([self.score(path) for path in reduced]) >= p["required_reliability"]:
                    next_streak = self.streak + 1
                    if next_streak >= 5:
                        desired, action, next_streak = reduced, "shrink", 0
            policies = dict(snapshot["policies"])
            policies[eid] = [self.wire(path) for path in desired]
            if policies != snapshot["policies"]:
                self.transport(source, "redundancy", {"generation": snapshot["generation"] + 1, "policies": policies})
            actual = self.transport(source, "redundancy")
            if actual["policies"] != policies:
                raise RuntimeError("policy readback mismatch")
            self.active, self.streak = tuple(desired), next_streak
            modeled = reliability([self.score(path) for path in desired])
            met, minimum_met = modeled >= p["required_reliability"], len(desired) >= p["min_paths"]
            reason = None
            if not met:
                reason = ("max_paths_reached" if len(desired) >= p["max_paths"] else
                          "grow_one_per_evaluation" if action == "grow" else
                          "candidate_pool_exhausted")
            report.update(applied=True, action=action, active_paths=policies[eid],
                          status="ok" if met and minimum_met else "unmet_reliability" if not met else "insufficient_paths",
                          reliability_met=met, min_paths_met=minimum_met, unmet_reason=reason,
                          path_count=len(desired), shrink_streak=self.streak,
                          modeled_reliability=modeled,
                          candidate_search="NSGA-II: population 24, generations 8, 20 shortest-path seeds")
        except Exception as exc:
            # Failed/incomplete evaluations are not consecutive shrink evidence.
            self.streak = 0
            report["error"] = str(exc)
        report["completed_at"] = time.time()
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--metrics", type=Path, help="configured NSGA-II metrics JSON; default: labelled synthetic modality values")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--poll", type=float, default=2)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if not math.isfinite(args.poll) or args.poll < .2:
        parser.error("poll must be at least 0.2 seconds")
    controller = RedundancyController(
        json.loads(args.topology.read_text())["gateway_configurations"],
        json.loads(args.profile.read_text()),
        metrics=json.loads(args.metrics.read_text()) if args.metrics else None, seed=args.seed,
    )
    with args.report.open("a") as stream:
        while True:
            result = controller.reconcile()
            stream.write(json.dumps(result) + "\n")
            stream.flush()
            if args.once:
                return 0 if result["applied"] else 1
            time.sleep(args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
