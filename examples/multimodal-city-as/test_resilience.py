"""Explicit destructive full40 elastic-routing and redundancy acceptance.

Run only against an isolated deployment with exclusive controller ownership.
The test changes a dedicated interface and a redundancy policy; report restoration
checks are mandatory. Reliability metrics are synthetic inputs, not guarantees.
"""
from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import time

ROOT = Path(__file__).resolve().parent


def load_controller():
    spec = importlib.util.spec_from_file_location("national_redundancy", ROOT / "controller/redundancy.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def dedicated_device(addresses, local_ip, management_ip):
    def has_address(item, address):
        return any(ipaddress.ip_address(value["local"]) == ipaddress.ip_address(address)
                   for value in item.get("addr_info", []))
    matches = [item for item in addresses if has_address(item, local_ip)]
    if (len(matches) != 1 or matches[0]["ifname"] == "lo"
            or has_address(matches[0], management_ip) or "UP" not in matches[0].get("flags", [])):
        raise ValueError("fault target must be one active dedicated non-management interface")
    return matches[0]["ifname"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--faults", action="store_true", help="required explicit permission for interface and policy mutation")
    args = parser.parse_args()
    if not args.faults:
        parser.error("refusing live state changes without explicit --faults")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("invalid Compose project")
    compose = args.compose.resolve()
    topology = json.loads((compose.parent / "resolved_topology.json").read_text())
    configs = topology.get("gateway_configurations", {})
    if len(configs) != 40 or not all(c.get("native_endpoint") for c in configs.values()):
        parser.error("requires all 40 national gateways and native business hosts")
    base = ["docker", "compose", "-p", args.project, "-f", str(compose)]
    services = json.loads(subprocess.check_output(base + ["config", "--format", "json"], text=True))["services"]
    running = set(subprocess.check_output(base + ["ps", "--status", "running", "--services"],
                                          text=True, timeout=60).splitlines())

    def service(config, business=False):
        node = config["name"].removeprefix("modal_") + "-business" if business else config["node"]
        matches = [name for name, value in services.items()
                   if name in running
                   and str(value.get("labels", {}).get("org.seedsecuritylabs.seedemu.meta.asn")) == str(config["asn"])
                   and value.get("labels", {}).get("org.seedsecuritylabs.seedemu.meta.nodename") == node]
        if len(matches) != 1:
            raise RuntimeError(f"expected one running service for {config['name']}/{node}")
        return matches[0]

    def execute(config, command, business=False):
        result = subprocess.run(base + ["exec", "-T", service(config, business)] + command,
                                capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise RuntimeError({"command": command, "stdout": result.stdout, "stderr": result.stderr})
        return result.stdout

    def request(config, path, payload=None, port=50051):
        code = ("import json,urllib.request; "
                f"p=json.loads({json.dumps(payload)!r}); "
                f"r=urllib.request.Request('http://{config['local_ip']}:{port}/{path}', "
                "data=None if p is None else json.dumps(p).encode(),headers={'Content-Type':'application/json'}); "
                "print(json.dumps(json.load(urllib.request.urlopen(r,timeout=3))))")
        return json.loads(execute(config, ["python3", "-c", code]))

    source, destination = configs["modal_beijing"], configs["modal_shenzhen"]
    eid = str(destination["endpoint_id"])
    profile = {"source": source["name"], "destination": destination["name"],
               "required_reliability": .9999, "min_paths": 2, "max_paths": 2,
               "metric_source": "synthetic .90 per-leg fault stimulus; not measured reliability",
               "leg_reliability": {n: {leg: .90 for leg in c["legs"]} for n, c in configs.items()}}
    results, original, fault = [], None, None

    def record(name, passed, evidence):
        results.append({"name": name, "passed": bool(passed), "evidence": evidence})
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({"status": "running", "results": results,
                                           "failures": [r["name"] for r in results if not r["passed"]]}, indent=2) + "\n")
        if not passed:
            raise AssertionError(name)

    def converge(controller, predicate, timeout=120):
        deadline = time.monotonic() + timeout
        seen = []
        while True:
            report = controller.reconcile()
            seen.append(report)
            if predicate(report):
                return seen
            if time.monotonic() >= deadline:
                raise TimeoutError(json.dumps(seen))
            time.sleep(1)

    def traffic(label):
        before = {"source": request(source, "telemetry"), "destination": request(destination, "telemetry")}
        ping = execute(source, ["ping", "-n", "-I", source["business_ip"], "-c", "3", "-W", "3",
                               destination["business_ip"]], business=True)
        time.sleep(.5)
        after = {"source": request(source, "telemetry"), "destination": request(destination, "telemetry")}
        delta = {side: {key: value - before[side].get(key, 0) for key, value in after[side].items()}
                 for side in after}
        record(label, delta["source"].get("copies_tx", 0) >= 6
               and delta["destination"].get("dedup_drops", 0) >= 3
               and delta["destination"].get("delivered_to_tun", 0) == 3,
               {"ping": ping, "delta": delta})

    try:
        original = request(source, "redundancy")
        if eid in original.get("policies", {}):
            raise ValueError("target redundancy policy already exists; use a clean deployment and no concurrent controller")
        controller = load_controller().RedundancyController(configs, profile, request)
        initialized = converge(controller, lambda r: r.get("applied") and r.get("path_count") == 2)
        installed = request(source, "redundancy")
        record("controller initializes two paths from live full40 probes",
               len(initialized[-1].get("observations", {})) == 40 and eid in installed["policies"],
               {"reconciles": initialized, "installed": installed})
        traffic("business copies deduplicate to one delivery")

        chosen = None
        for path in controller.active:
            for node, leg_id in path:
                config, leg = configs[node], configs[node]["legs"][leg_id]
                local = leg.get("local_ip")
                if local and local != config["local_ip"] and leg["modality"] != "scion":
                    if sum(value.get("local_ip") == local for value in config["legs"].values()) == 1:
                        chosen = node, leg_id
                        break
            if chosen:
                break
        if not chosen:
            raise RuntimeError("no active dedicated non-management leg; refuse a broader fault")
        node, leg_id = chosen
        config, leg = configs[node], configs[node]["legs"][leg_id]
        addresses = json.loads(execute(config, ["ip", "-j", "addr", "show"]))
        device = dedicated_device(addresses, leg["local_ip"], config["local_ip"])
        fault = (config, device)
        execute(config, ["ip", "link", "set", "dev", device, "down"])
        repaired = converge(controller, lambda r: r.get("applied") and r.get("action") == "repair"
                             and r.get("observations", {}).get(node, {}).get(leg_id, {}).get("status") == "down")
        current = request(source, "redundancy")
        record("probe-driven elastic repair excludes failed leg",
               current["policies"][eid] != installed["policies"][eid]
               and all((node, leg_id) not in p for p in controller.active)
               and repaired[-1].get("path_count") == 2,
               {"fault": {"node": node, "leg": leg_id, "device": device}, "reconciles": repaired})
        traffic("traffic continues after elastic repair")
        execute(config, ["ip", "link", "set", "dev", device, "up"])
        fault = None
        recovered = converge(controller, lambda r: r.get("applied")
                             and r.get("observations", {}).get(node, {}).get(leg_id, {}).get("status") == "up")
        record("interface recovers and probe returns up", True, recovered)

        retained = request(source, "redundancy")
        def unreachable(cfg, path, payload=None):
            return request(cfg, path, payload, port=1 if cfg["name"] == node and path == "probes" else 50051)
        controller.streak = 4
        controller.transport = unreachable
        failed = controller.reconcile()
        after_failure = request(source, "redundancy")
        record("management-client failure fails closed without policy rewrite",
               not failed.get("applied") and controller.streak == 0 and after_failure == retained,
               {"fault_scope": "closed client port only", "reconcile": failed})

        fresh = load_controller().RedundancyController(configs, profile, request)
        adopted = fresh.reconcile()
        record("fresh controller object adopts installed paths",
               adopted.get("applied") and adopted.get("adopted_installed_policy")
               and adopted.get("action") == "hold" and request(source, "redundancy") == retained,
               {"scope": "in-memory object reconstruction, not process/gateway restart", "report": adopted})
    except Exception as exc:
        results.append({"name": "execution", "passed": False, "evidence": repr(exc)})
    finally:
        if fault is not None:
            try:
                execute(fault[0], ["ip", "link", "set", "dev", fault[1], "up"])
                results.append({"name": "restoration: interface up", "passed": True})
            except Exception as exc:
                results.append({"name": "restoration: interface", "passed": False, "evidence": str(exc)})
        if original is not None:
            try:
                current = request(source, "redundancy")
                if current["policies"] != original["policies"]:
                    request(source, "redundancy", {"generation": current["generation"] + 1,
                                                    "policies": original["policies"]})
                restored = request(source, "redundancy")
                if restored["policies"] != original["policies"]:
                    raise RuntimeError("policy readback mismatch")
                results.append({"name": "restoration: original policies", "passed": True, "evidence": restored})
            except Exception as exc:
                results.append({"name": "restoration: policies", "passed": False, "evidence": str(exc)})
    report = {"status": "completed", "project": args.project, "compose": str(compose),
              "semantics": "real full40 probes/traffic and one dedicated interface fault; reliability stimulus synthetic",
              "results": results, "failures": [r["name"] for r in results if not r["passed"]]}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"checks": len(results), "failures": report["failures"]}))
    return bool(report["failures"])


if __name__ == "__main__":
    raise SystemExit(main())
