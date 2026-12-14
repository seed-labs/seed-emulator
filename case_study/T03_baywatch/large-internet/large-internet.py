#!/usr/bin/env python3
"""Compile the bundled 100-AS plan to Kubernetes manifests and image contexts.

Read the local BayWatch macvlan trunk configuration and use the SeedEMU
checkout containing this script. Compilation runs locally in a new output directory.
"""

import argparse
import json
from pathlib import Path
import sys

import yaml

from experimentSites import LARGE, SOURCE, TOPOLOGY

REPO = next(p for p in LARGE.parents if (p / "seedemu").is_dir() and (p / "setup.py").is_file())
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(TOPOLOGY))

from buildEmulator import buildEmulator
from seedemu.compiler import KubernetesCompiler


class TrunkCompiler(KubernetesCompiler):
    """Assign each generated macvlan network a dedicated BayWatch VLAN."""

    def __init__(self, settings):
        """Read the compiler, macvlan and trunk fields from the BayWatch settings."""
        compiler, cni, fabric = (settings[name] for name in ("compiler", "cni", "fabric"))
        if cni["cniType"] != "macvlan" or cni["localLinkCniType"] != "macvlan" or not fabric["macvlanVlanMode"]:
            raise ValueError("This topology expects the BayWatch macvlan VLAN fabric")
        super().__init__(registry_prefix=compiler["registryPrefix"],
                         namespace=compiler["namespace"],
                         image_pull_policy=compiler["imagePullPolicy"], cni_type="macvlan",
                         namingScheme="as{asn}{role}-{name}-{primaryIp}")
        self.mtu = fabric["mtu"]
        slots = []
        for trunk in fabric["vlanTrunks"]:
            first, last = trunk["vlanStart"], trunk["vlanEnd"]
            if not 1 <= first <= last <= 4094:
                raise ValueError(f"Invalid VLAN range in {trunk['name']}")
            slots.extend((trunk["masterInterface"], vid, trunk["name"]) for vid in range(first, last + 1))
        if len(slots) != len({(master, vid) for master, vid, _ in slots}):
            raise ValueError("Configured VLAN ranges overlap on one master interface")
        self.slots = iter(slots)

    def _compileNetK8s(self, net):
        """Add the next physical trunk subinterface to the native manifest for net."""
        manifest = super()._compileNetK8s(net)
        slot = next(self.slots, None)
        if slot is None:
            raise ValueError("There are more topology networks than configured trunk VLANs")
        master, vid, trunk = slot
        interface = f"{master}.{vid}"
        spec = json.loads(manifest["spec"]["config"])
        spec.update(master=interface, mtu=self.mtu)
        manifest["spec"]["config"] = json.dumps(spec)
        for name, value in (("vlan-id", str(vid)), ("vlan-base-interface", master),
                            ("vlan-master-interface", interface), ("vlan-trunk", trunk)):
            manifest["metadata"]["annotations"][self._metaKey(name)] = value
        return manifest


def compileTopology():
    """Read the local JSON and config and write Kubernetes resources to the CLI output path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=LARGE / "config.yaml")
    parser.add_argument("--output", type=Path, default=LARGE / "output")
    args = parser.parse_args()
    output = args.output.expanduser().resolve()
    if output.exists():
        parser.error(f"Choose a new output path: {output}")
    plan = json.loads((TOPOLOGY / "topology/topology.json").read_text())
    compiler = TrunkCompiler(yaml.safe_load(args.config.read_text()))
    emu = buildEmulator(plan)
    base = emu.getLayer("Base")
    base.getAutonomousSystem(int(SOURCE[0])).getRouter(SOURCE[1]).addSoftware("python3")
    emu.render()
    output.parent.mkdir(parents=True, exist_ok=True)
    emu.compile(compiler, str(output))
    print(f"Compiled {plan['counts']['containers']} workloads in {output}")


if __name__ == "__main__":
    compileTopology()
