"""Consolidated national full40 dataplane and controller smoke tests.

Runs against one isolated live Compose deployment and writes incremental reports.
No carrier faults or route-policy mutation are performed here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

MODES = ("ipv4", "ipv6", "geonet", "mpls", "scion")
CHAIN = (("beijing", "guangzhou", "ipv4-link-004"),
         ("guangzhou", "shenzhen", "geonet-link-017"),
         ("shenzhen", "zhuhai", "mpls-link-034"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", type=Path, default=os.environ.get("TEST_RUNNER_COMPOSE_FILE"))
    parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME"))
    parser.add_argument("--report", type=Path,
                        default=Path(os.environ["TEST_RUNNER_ARTIFACT_DIR"]) / "national-runtime.json"
                        if os.environ.get("TEST_RUNNER_ARTIFACT_DIR") else None)
    args = parser.parse_args()
    if not args.compose or not args.project or not args.report:
        parser.error("provide --compose, --project and --report or use lifecycle environment")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project):
        parser.error("invalid Compose project")
    compose = args.compose.resolve()
    snapshot = json.loads((compose.parent / "resolved_topology.json").read_text())
    configs = snapshot.get("gateway_configurations", {})
    deployment = snapshot.get("national_deployment", {})
    if snapshot.get("profile") != "national" or len(configs) != 40 or len(deployment.get("transport_links", [])) != 130:
        parser.error("requires a full40 national five-modality deployment")
    base = ["docker", "compose", "-p", args.project, "-f", str(compose)]
    services_json = json.loads(subprocess.check_output(base + ["config", "--format", "json"], text=True))["services"]
    running = set(subprocess.check_output(base + ["ps", "--status", "running", "--services"],
                                          text=True, timeout=60).splitlines())

    def service(city, role):
        config = configs["modal_" + city]
        node = config["node"] if role == "gateway" else city + "-" + role
        matches = [name for name, spec in services_json.items()
                   if name in running
                   and str(spec.get("labels", {}).get("org.seedsecuritylabs.seedemu.meta.asn")) == str(config["asn"])
                   and spec.get("labels", {}).get("org.seedsecuritylabs.seedemu.meta.nodename") == node]
        if len(matches) != 1:
            raise RuntimeError(f"expected one running service for {city}/{node}, got {matches}")
        return matches[0]

    def execute(city, role, command, timeout=30):
        result = subprocess.run(base + ["exec", "-T", service(city, role)] + command,
                                capture_output=True, text=True, timeout=timeout)
        return result

    def request(city, path):
        config = configs["modal_" + city]
        code = ("import json,urllib.request; "
                f"print(json.dumps(json.load(urllib.request.urlopen('http://{config['local_ip']}:50051/{path}',timeout=4))))")
        result = execute(city, "business", ["python3", "-c", code])
        if result.returncode:
            raise RuntimeError(result.stderr)
        return json.loads(result.stdout)

    saved_routes = {}

    def set_leg(city, destination, leg):
        current = request(city, "routes")
        saved_routes.setdefault(city, current["routes_by_id"])
        routes = dict(current["routes_by_id"])
        routes[str(configs["modal_" + destination]["endpoint_id"])] = {"action": "forward", "leg": leg}
        payload = {"generation": current["generation"] + 1, "routes_by_id": routes}
        config = configs["modal_" + city]
        code = ("import json,urllib.request; d=json.loads(" + repr(json.dumps(payload)) + "); "
                f"r=urllib.request.Request('http://{config['local_ip']}:50051/routes',data=json.dumps(d).encode(),headers={{'Content-Type':'application/json'}}); "
                "print(urllib.request.urlopen(r,timeout=4).read().decode())")
        result = execute(city, "business", ["python3", "-c", code])
        if result.returncode:
            raise RuntimeError(result.stderr)

    def restore_routes():
        failures = []
        for city, routes in saved_routes.items():
            try:
                current = request(city, "routes")
                config = configs["modal_" + city]
                payload = {"generation": current["generation"] + 1, "routes_by_id": routes}
                code = ("import json,urllib.request; d=json.loads(" + repr(json.dumps(payload)) + "); "
                        f"r=urllib.request.Request('http://{config['local_ip']}:50051/routes',data=json.dumps(d).encode(),headers={{'Content-Type':'application/json'}}); "
                        "print(urllib.request.urlopen(r,timeout=4).read().decode())")
                result = execute(city, "business", ["python3", "-c", code])
                if result.returncode:
                    raise RuntimeError(result.stderr)
            except Exception as exc:
                failures.append({"city": city, "error": repr(exc)})
        return failures

    args.report.parent.mkdir(parents=True, exist_ok=True)
    results = []

    def record(name, passed, evidence):
        results.append({"name": name, "passed": bool(passed), "evidence": evidence})
        args.report.write_text(json.dumps({"status": "running", "semantics": "full40 carrier/application checks; no injected failures",
                                           "results": results,
                                           "failures": [r["name"] for r in results if not r["passed"]]}, indent=2) + "\n")
        if not passed:
            raise AssertionError(name)

    try:
        record("40 gateways and native business hosts", len(configs) == 40
               and all(c.get("native_endpoint") for c in configs.values()),
               {"gateways": len(configs), "business_hosts": sum(bool(c.get("native_endpoint")) for c in configs.values())})
        for city, config in sorted(configs.items()):
            health = request(city.removeprefix("modal_"), "health")
            record("gateway healthy: " + city, health.get("status") == "ok", health)

        links = deployment["transport_links"]
        counts = {mode: sum(link["modality"] == mode for link in links) for mode in MODES}
        record("all five modalities present", counts == {"ipv4": 55, "geonet": 55, "ipv6": 5, "mpls": 5, "scion": 10}, counts)
        for mode in MODES:
            link = next(item for item in links if item["modality"] == mode)
            left, right = link["from_city"], link["to_city"]
            for src, dst in ((left, right), (right, left)):
                source, destination = configs["modal_" + src], configs["modal_" + dst]
                before = request(src, "telemetry")
                outcomes = []
                for v6 in (False, True):
                    target = destination["business_ipv6" if v6 else "business_ip"]
                    cmd = ["ping", "-6" if v6 else "-4", "-c", "2", "-W", "3", "-s", "1300", target]
                    outcome = execute(src, "business", cmd)
                    outcomes.append({"v6": v6, "exit": outcome.returncode,
                                     "output": outcome.stdout + outcome.stderr})
                after = request(src, "telemetry")
                tx = after.get("tx_modality:" + mode, 0) > before.get("tx_modality:" + mode, 0)
                record("carrier " + mode + " " + src + "->" + dst,
                       all(item["exit"] == 0 for item in outcomes),
                       {"link": link, "traffic": outcomes, "tx_counter_advanced": tx})

        for left, right, leg in CHAIN:
            set_leg(left, "zhuhai", leg)
            set_leg(right, "beijing", leg)
        cross = []
        for src, dst in (("beijing", "zhuhai"), ("zhuhai", "beijing")):
            for v6 in (False, True):
                address = configs["modal_" + dst]["business_ipv6" if v6 else "business_ip"]
                result = execute(src, "business", ["ping", "-6" if v6 else "-4", "-c", "2", "-W", "3", "-s", "1300", address])
                cross.append({"src": src, "dst": dst, "v6": v6, "exit": result.returncode,
                              "output": result.stdout + result.stderr})
        record("cross-modal native-host traffic", all(x["exit"] == 0 for x in cross), cross)

        for v6 in (False, True):
            dst = configs["modal_suzhou"]["business_ipv6" if v6 else "business_ip"]
            family = "socket.AF_INET6" if v6 else "socket.AF_INET"
            server_code = ("import socket; "
                           f"s=socket.socket({family},socket.SOCK_STREAM); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); "
                           "s.settimeout(60); "
                           f"s.bind(({dst!r},18095)); s.listen(1); c,_=s.accept(); "
                           "data=bytes(range(256))*4096; c.sendall(data); c.shutdown(socket.SHUT_WR); c.close(); s.close()")
            server = subprocess.Popen(base + ["exec", "-T", service("suzhou", "business"), "python3", "-c", server_code],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                time.sleep(1)
                client_code = ("import socket,hashlib; "
                               f"s=socket.create_connection(({dst!r},18095),timeout=40); "
                               "h=hashlib.sha256(); total=0\nwhile True:\n data=s.recv(65536)\n if not data: break\n h.update(data); total+=len(data)\nprint(total,h.hexdigest())\n")
                client = execute("beijing", "business", ["python3", "-c", client_code], timeout=50)
                expected = "1048576 " + hashlib.sha256(bytes(range(256)) * 4096).hexdigest()
                record("1MiB TCP IPv" + ("6" if v6 else "4"), client.returncode == 0 and client.stdout.strip() == expected,
                       client.stdout + client.stderr)
            finally:
                try:
                    server.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    server.terminate()
                    server.communicate(timeout=5)

    except Exception as exc:
        results.append({"name": "execution", "passed": False, "evidence": repr(exc)})
    restoration_failures = restore_routes()
    results.append({"name": "restoration: original destination routes",
                    "passed": not restoration_failures,
                    "evidence": restoration_failures or {"cities": len(saved_routes)}})
    report = {"status": "completed", "semantics": "full40 actual carrier/application sample; not all 130 edges or production guarantees",
              "results": results, "failures": [r["name"] for r in results if not r["passed"]]}
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"checks": len(results), "failures": report["failures"]}))
    return bool(report["failures"])


if __name__ == "__main__":
    raise SystemExit(main())
