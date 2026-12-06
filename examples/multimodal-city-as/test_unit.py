"""Fast offline contracts for the 40-city multimodal example."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_module(name, path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


topology_data = load_module("topology_data", ROOT / "topology_data.py")
transport_plan = load_module("transport_plan", ROOT / "transport_plan.py")


class NationalTopologyTests(unittest.TestCase):
    def test_national_topology_and_plan_inventory(self):
        topology = topology_data.load_topology(profile="national")
        plan = transport_plan.load_transport_plan(topology)
        self.assertEqual((len(topology["cities"]), len(topology["underlay_links"])), (40, 55))
        self.assertEqual((len(plan["nodes"]), len(plan["links"])), (40, 130))
        counts = {mode: sum(link["modality"] == mode for link in plan["links"])
                  for mode in transport_plan.MODES}
        self.assertEqual(counts, {"ipv4": 55, "geonet": 55, "ipv6": 5, "mpls": 5, "scion": 10})
        self.assertEqual(len({node["eid"] for node in plan["nodes"]}), 40)

    def test_bad_topology_and_transport_edges_are_rejected(self):
        data = copy.deepcopy(topology_data.read_json(ROOT / "data/national_topology.json"))
        schema = topology_data.read_json(ROOT / "data/national_topology.schema.json")
        data["underlay_links"][0]["to_city"] = "not-a-city"
        with self.assertRaises(topology_data.DataError):
            topology_data.validate_dataset(data, schema)
        topology = topology_data.load_topology(profile="national")
        broken = json.loads((ROOT / "data/national_transport_plan.json").read_text())
        broken["links"] = [link for link in broken["links"] if link["modality"] != "scion"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken-plan.json"
            path.write_text(json.dumps(broken))
            with self.assertRaises(ValueError):
                transport_plan.load_transport_plan(topology, path)

    def test_modality_and_adjacency_contract_rejects_bad_values(self):
        topology = topology_data.load_topology(profile="national")
        plan = json.loads((ROOT / "data/national_transport_plan.json").read_text())
        broken = copy.deepcopy(plan)
        broken["links"][0]["modality"] = "unknown-mode"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad-mode-plan.json"
            path.write_text(json.dumps(broken))
            with self.assertRaises(ValueError):
                transport_plan.load_transport_plan(topology, path)


class ControllerContracts(unittest.TestCase):
    def setUp(self):
        self.configs = {
            name: {"name": name, "endpoint_id": i + 1, "local_ip": f"10.0.0.{i+1}",
                   "legs": {peer: {"peer": peer, "modality": "geonet"}
                            for peer in ("a", "b", "c") if peer != name}}
            for i, name in enumerate(("a", "b", "c"))
        }
        self.observations = {
            name: {leg: {"status": "up"} for leg in config["legs"]}
            for name, config in self.configs.items()
        }
        self.resilient = load_module("resilient", ROOT / "controller/resilient.py")

    def test_bfs_routes_are_acyclic_and_failover_uses_live_edges(self):
        tables, missing = self.resilient.destination_tables(self.configs, self.observations)
        self.assertFalse(missing)
        for destination, config in self.configs.items():
            eid = str(config["endpoint_id"])
            self.assertEqual(tables[destination][eid], {"action": "deliver"})
            for source in self.configs:
                visited, current = set(), source
                while current != destination:
                    self.assertNotIn(current, visited)
                    visited.add(current)
                    route = tables[current][eid]
                    self.assertEqual(route["action"], "forward")
                    leg = self.configs[current]["legs"][route["leg"]]
                    self.assertEqual(self.observations[current][route["leg"]]["status"], "up")
                    current = leg["peer"]
        self.observations["a"]["b"]["status"] = "down"
        tables, missing = self.resilient.destination_tables(self.configs, self.observations)
        self.assertFalse(missing)
        self.assertNotEqual(tables["a"]["2"]["leg"], "b")

    def test_redundancy_policy_validation_and_configured_metric_semantics(self):
        redundancy = load_module("redundancy", ROOT / "controller/redundancy.py")
        profile = {"source": "a", "destination": "c", "required_reliability": .999,
                   "min_paths": 1, "max_paths": 2,
                   "metric_source": "synthetic unit-test input; not measured",
                   "leg_reliability": {n: {leg: .9 for leg in c["legs"]}
                                       for n, c in self.configs.items()}}
        controller = redundancy.RedundancyController(self.configs, profile, lambda *_: {})
        self.assertFalse(controller._initialized)
        bad = copy.deepcopy(profile)
        bad["leg_reliability"]["a"].pop("b")
        with self.assertRaises(ValueError):
            redundancy.RedundancyController(self.configs, bad, lambda *_: {})


class ManifestContracts(unittest.TestCase):
    def test_only_national_full40_tests_are_default_and_faults_are_separate(self):
        import yaml
        manifest = yaml.safe_load((ROOT / "example.yaml").read_text())
        self.assertIn("--national-transport-plan", manifest["compile"]["args"])
        scripts = [Path(test["script"]).name for test in manifest["test_programs"]]
        self.assertEqual(scripts, ["test_runtime.py"])
        self.assertFalse(any(test.get("args") for test in manifest["test_programs"]))


if __name__ == "__main__":
    unittest.main()
