"""Resolve the two BayWatch sites in the bundled topology and find the source workload."""
import csv
from pathlib import Path
import subprocess

import yaml

LARGE = Path(__file__).resolve().parent
TOPOLOGY = LARGE / "transit100_topozoo50"
INVENTORY = TOPOLOGY / "topology/interfaces.csv"
# Simulation ASN, node and SEED interface. Both sites are on the AS1001 ring.
SOURCE = ("1001", "r1", "net0")
TARGET = ("1001", "r21", "net2")


def readEndpointAddresses():
    """Return the source and target IPv4 addresses from the compiled topology's inventory."""
    addresses = {}
    with INVENTORY.open(newline="") as stream:
        for row in csv.DictReader(stream):
            site = (row["scope"], row["node"], row["network"])
            if site in (SOURCE, TARGET):
                if site in addresses:
                    raise ValueError(f"Duplicate site in {INVENTORY}: {site}")
                addresses[site] = row["address"]
    return addresses[SOURCE], addresses[TARGET]


def sourceCommand(config, kubeconfig, *, stdin=False):
    """Return kubectl exec argv for the one source deployment in the configured namespace."""
    namespace = yaml.safe_load(config.read_text())["compiler"]["namespace"]
    kubectl = ["kubectl", "--kubeconfig", str(kubeconfig), "-n", namespace]
    selector = f"seedemu.io/asn={SOURCE[0]},seedemu.io/name={SOURCE[1]}"
    resources = subprocess.check_output([*kubectl, "get", "deployment", "-l", selector, "-o", "name"],
                                        text=True).splitlines()
    if len(resources) != 1:
        raise ValueError(f"Expected one deployment for {selector} in {namespace}, got {resources}")
    return [*kubectl, "exec", *(["-i"] if stdin else []), resources[0], "--"]
