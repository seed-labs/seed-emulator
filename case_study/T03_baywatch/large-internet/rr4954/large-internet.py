#!/usr/bin/env python3
"""Compile the full RR4954 backbone and BayWatch hosts locally, producing native K8s manifests.

Reads config.yaml and monitoring-sites.json. Use --output for an empty
output directory. Compilation writes image build contexts without contacting K3s.
"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

import yaml

HERE = Path(__file__).resolve().parent
REPO = next(p for p in HERE.parents if (p / "setup.py").is_file() and (p / "seedemu").is_dir())
BACKBONE = HERE.parents[2] / "T01_lars/large-internet/topology"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(BACKBONE))
from seedemu.compiler import KubernetesCompiler
from topology.buildExperiment import attachHosts, configureHosts, resolveWorkloads


def compileExperiment(config, plan_path, output):
    """Compile selected plan_path endpoints and the complete RR4954 graph using config into output."""
    from readBackbone import buildBackbone

    settings = yaml.safe_load(config.read_text())
    spec, cni, fabric = (settings[k] for k in ("compiler", "cni", "fabric"))
    output = (output or HERE / spec["output"]).resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"Choose an empty output directory: {output}")
    plan = json.loads(plan_path.read_text())
    for name, digest in plan["inputs_sha256"].items():
        if sha256((BACKBONE / "input" / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Site plan belongs to a different {name}")
    emu, base, _, _, _, counts = buildBackbone()
    hosts = attachHosts(base, plan)
    emu.render()
    manifest = configureHosts(hosts)
    engine = KubernetesCompiler(
        registry_prefix=spec["registryPrefix"], namespace=spec["namespace"],
        use_multus=True, internetMapEnabled=False, generate_services=False,
        scheduling_strategy=spec["schedulingStrategy"], image_pull_policy=spec["imagePullPolicy"],
        cni_type=cni["cniType"], local_link_cni_type=cni["localLinkCniType"],
        cni_master_interface=cni["defaultMasterInterface"], cni_mtu=fabric["mtu"],
        macvlan_vlan_mode=fabric["macvlanVlanMode"], macvlan_vlan_id_start=fabric["vlanStart"],
        macvlan_vlan_trunks=fabric["vlanTrunks"],
    )
    emu.compile(engine, str(output), override=True)
    images = (output / "images.txt").read_text().splitlines()
    expected = counts["base_routers"] + counts["ix"] + len(hosts)
    if len(images) != expected or len(set(images)) != expected:
        raise RuntimeError(f"Expected {expected} distinct workloads, got {len(set(images))}")
    k8s = output / "k8s.yaml"
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": spec["namespace"]}}
    workload_yaml = k8s.read_text()
    resolveWorkloads(manifest, spec["namespace"], workload_yaml)
    k8s.write_text(yaml.safe_dump(namespace) + "---\n" + workload_yaml)
    (output / "images.yaml").write_text(yaml.safe_dump({"images": [
        {"name": image, "context": image.rsplit("/", 1)[1].split(":")[0]} for image in images
    ]}, sort_keys=False))
    manifest.update(namespace=spec["namespace"], site_plan_sha256=sha256(plan_path.read_bytes()).hexdigest(),
                    counts=dict(counts, study_hosts=len(hosts), compiled_workloads=expected))
    (output / "baywatch-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"Compiled {len(images)} workloads in {output}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--config", type=Path, default=HERE / "config.yaml")
    parser.add_argument("--plan", type=Path, default=HERE / "monitoring-sites.json")
    args = parser.parse_args()
    compileExperiment(args.config, args.plan, args.output)
