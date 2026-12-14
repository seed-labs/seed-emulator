#!/usr/bin/env python3
"""Show or set egress delay on the running mini diamond's secondary ingress link ix32."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

MINI = Path(__file__).resolve().parent
sys.path.insert(0, str(MINI.parent / "code"))
from linkDelay import addDelayArguments, configureDelay, readDelay


def readFib(action):
    """Apply action to this case's ingress and return the actual kernel route."""
    output = subprocess.check_output(
        ["docker", "exec", "t03-baywatch-ingress", "sh", "/baywatch-path.sh", action],
        text=True, timeout=10)
    route, = json.loads(output)
    if route["dst"] != "198.18.35.0/24":
        raise RuntimeError(f"Unexpected target route: {route}")
    return route


def callRouter(router, *args):
    """Apply one iproute2 operation on a dedicated case router."""
    subprocess.run(["docker", "exec", "t03-baywatch-" + router, "ip", *args], check=True)


def setTopology(up):
    """Change both ends of ingress-minor and refresh the affected static routes."""
    if not up:
        readFib("withdraw")
    for name in ("ingress", "minor"):
        callRouter(name, "link", "set", "dev", "ix32", "up" if up else "down")
    if up:
        callRouter(
            "minor", "route", "replace", "198.18.30.0/24", "via", "198.18.32.10", "dev", "ix32"
        )
        readFib("restore")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    addDelayArguments(parser)
    args = parser.parse_args()
    command = ["docker", "compose", "-f", str(MINI / "output/docker-compose.yml"),
               "exec", "-T", "brdnode_210_ingress"]
    configureDelay(command, "ix32", readDelay(parser, args))
