#!/usr/bin/env python3
"""Run the b61 SeedEMU Kubernetes workflow through seedemu.k8sTools.

This file is intentionally a thin example-local entrypoint. The reusable
implementation lives in seedemu.k8sTools.K8sTools.
"""
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[3]
repo_root = str(REPO_ROOT)
if repo_root in sys.path:
    sys.path.remove(repo_root)
sys.path.insert(0, repo_root)
from seedemu.k8sTools import K8sTools


if __name__ == "__main__":
    # Prefer the client installed by prepare.sh for this example only.
    kubectl = Path.home() / ".local" / "share" / "seedemu" / "bin" / "kubectl"
    if kubectl.is_file() and os.access(kubectl, os.X_OK):
        os.environ["PATH"] = os.pathsep.join((str(kubectl.parent), os.environ.get("PATH", os.defpath)))
    raise SystemExit(K8sTools().runCli())
