"""Optional destination-tree controller for trusted isolated experiments."""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
import ipaddress
import importlib.util
import math
from pathlib import Path
import time
import urllib.request


def request(config, path, payload=None):
    body = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        f"http://{config['local_ip']}:50051/{path}",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=3) as response:
        return json.load(response)


def validate_configs(configs):
    if not isinstance(configs, dict) or not configs:
        raise ValueError("gateway_configurations must be a nonempty object")
    eids, addresses = set(), set()
    for name, config in configs.items():
        if not isinstance(config, dict) or config.get("name") != name:
            raise ValueError("gateway key and name must agree")
        eid = config.get("endpoint_id")
        if type(eid) is not int or not 0 < eid <= 0xFFFFFFFF or eid in eids:
            raise ValueError("endpoint IDs must be unique positive 32-bit integers")
        address = str(ipaddress.IPv4Address(config.get("local_ip")))
        if address in addresses:
            raise ValueError("management addresses must be unique")
        eids.add(eid)
        addresses.add(address)
        if not isinstance(config.get("legs"), dict):
            raise ValueError("legs must be an object")
        for leg in config["legs"].values():
            if not isinstance(leg, dict) or leg.get("peer") not in configs or leg["peer"] == name:
                raise ValueError("invalid gateway peer")
            if leg.get("modality") not in {"ipv4", "ipv6", "geonet", "mpls", "scion"}:
                raise ValueError("unsupported leg modality")


def destination_tables(configs, observations):
    reverse = {name: [] for name in configs}
    for name, config in configs.items():
        for leg_id, leg in sorted(config["legs"].items()):
            if leg["peer"] not in configs:
                raise ValueError("leg references unknown gateway")
            if observations.get(name, {}).get(leg_id, {}).get("status") == "up":
                reverse[leg["peer"]].append((name, leg_id))
    tables = {name: {} for name in configs}
    unreachable = []
    for destination, config in configs.items():
        eid = str(config["endpoint_id"])
        tables[destination][eid] = {"action": "deliver"}
        reached, queue = {destination}, deque([destination])
        while queue:
            current = queue.popleft()
            for predecessor, leg_id in sorted(reverse[current]):
                if predecessor not in reached:
                    reached.add(predecessor)
                    queue.append(predecessor)
                    tables[predecessor][eid] = {"action": "forward", "leg": leg_id}
        unreachable.extend(
            {"source": name, "destination": destination} for name in configs if name not in reached
        )
    return tables, unreachable


class Controller:
    def __init__(self, configs, transport=request, policy="bfs", metrics=None, seed=0):
        validate_configs(configs)
        if policy not in {"bfs", "nsgaii-shadow", "nsgaii-compatible-tree"}:
            raise ValueError("unsupported policy")
        self.policy, self.metrics, self.seed = policy, metrics, seed
        self.configs = configs
        self.transport = transport

    def reconcile(self):
        started = time.time()

        def observe(item):
            name, config = item
            try:
                metrics = self.transport(config, "probes")
                if not isinstance(metrics, dict) or any(
                    not isinstance(metrics.get(leg), dict)
                    or metrics[leg].get("status") not in {"up", "down", "unknown", "unsupported"}
                    for leg in config["legs"]
                ):
                    raise ValueError("invalid or incomplete probe response")
                return name, metrics, None
            except Exception as exc:
                return name, {}, str(exc)

        with ThreadPoolExecutor(max_workers=min(8, len(self.configs))) as executor:
            samples = list(executor.map(observe, self.configs.items()))
        observations = {name: metrics for name, metrics, _ in samples}
        tables, unreachable = destination_tables(self.configs, observations)
        report = {
            "timestamp": started,
            "observed_at": time.time(),
            "observations": observations,
            "observation_errors": {n: err for n, _, err in samples if err},
            "unreachable": unreachable,
            "desired": tables,
            "agents": {},
        }
        if self.policy == "nsgaii-shadow":
            try:
                if report["observation_errors"]:
                    raise ValueError("probe responses incomplete; shadow analysis unavailable")
                spec = importlib.util.spec_from_file_location(
                    "modal_shadow", Path(__file__).with_name("shadow.py")
                )
                shadow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(shadow)
                report["candidate_analysis"] = shadow.analyze(
                    self.configs, observations, self.metrics, self.seed
                )
            except Exception as exc:
                report["candidate_analysis"] = {
                    "policy": "nsgaii-shadow",
                    "analysis_only": True,
                    "optimization_applied": False,
                    "status": "error",
                    "error": str(exc),
                }
        report["forwarding_policy"] = "bfs"
        if (
            self.policy == "nsgaii-compatible-tree"
            and not unreachable
            and not report["observation_errors"]
        ):
            try:
                spec = importlib.util.spec_from_file_location(
                    "modal_compatible_tree", Path(__file__).with_name("compatible_tree.py")
                )
                planner = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(planner)
                tables, analysis, tree = planner.plan(
                    self.configs, observations, self.metrics, self.seed, tables
                )
                report["desired"] = tables
                report["candidate_analysis"] = analysis
                report["tree_selection"] = tree
                report["forwarding_policy"] = "nsgaii-compatible-tree"
            except Exception as exc:
                report["tree_selection"] = {
                    "status": "error",
                    "error": str(exc),
                    "fallback": "whole_policy_bfs",
                    "optimization_applied": False,
                }
        if unreachable or report["observation_errors"]:
            report["applied"] = False
            report["reason"] = "incomplete topology; existing tables retained"
            report["completed_at"] = time.time()
            return report

        def apply(item):
            name, config = item
            try:
                current = self.transport(config, "routes")
                if (
                    type(current["generation"]) is not int
                    or current["generation"] < 0
                    or not isinstance(current["routes_by_id"], dict)
                ):
                    raise ValueError("invalid route snapshot")
                if current["routes_by_id"] != tables[name]:
                    self.transport(
                        config,
                        "routes",
                        {
                            "generation": current["generation"] + 1,
                            "routes_by_id": tables[name],
                        },
                    )
                actual = self.transport(config, "routes")
                return name, {"applied": actual["routes_by_id"] == tables[name], "actual": actual}
            except Exception as exc:
                return name, {"applied": False, "error": str(exc)}

        with ThreadPoolExecutor(max_workers=min(8, len(self.configs))) as executor:
            report["agents"] = dict(executor.map(apply, self.configs.items()))
        report["applied"] = all(result["applied"] for result in report["agents"].values())
        if report["forwarding_policy"] == "nsgaii-compatible-tree":
            report["tree_selection"]["optimization_applied"] = bool(
                report["applied"] and report["tree_selection"]["optimization_selected"]
            )
        report["completed_at"] = time.time()
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--poll", type=float, default=2)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--policy", choices=["bfs", "nsgaii-shadow", "nsgaii-compatible-tree"], default="bfs"
    )
    parser.add_argument(
        "--metrics",
        type=Path,
        help="Explicit per-leg experimental metric JSON for NSGA-II policies",
    )
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    if args.policy != "bfs" and args.metrics is None:
        parser.error("--metrics is required for NSGA-II policies")
    if not math.isfinite(args.poll) or args.poll < 0.2:
        parser.error("poll must be at least 0.2 seconds")
    configs = json.loads(args.topology.read_text())["gateway_configurations"]
    metrics = json.loads(args.metrics.read_text()) if args.metrics else None
    controller = Controller(configs, policy=args.policy, metrics=metrics, seed=args.seed)
    with args.report.open("a", encoding="utf-8") as stream:
        while True:
            result = controller.reconcile()
            stream.write(json.dumps(result) + "\n")
            stream.flush()
            if args.once:
                return 0 if result["applied"] else 1
            time.sleep(args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
