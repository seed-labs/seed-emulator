#!/usr/bin/env python3
"""Plot directed-edge coverage and mean probe packets per snapshot from a mini summary."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


def plotTopologyEdges(summary, output):
    """Read the paired phases in summary and write the comparison figure to output."""
    phases = json.loads(summary.read_text())["phases"]
    names = [name for name, rows in phases.items() if "cold" in rows and "history" in rows]
    fig, (edges, probes) = plt.subplots(2, sharex=True, figsize=(8, 5), layout="constrained")
    for method, offset, color in [("cold", -0.18, "#ad5c37"), ("history", 0.18, "#386b83")]:
        rows = [phases[name][method] for name in names]
        x = [i + offset for i in range(len(names))]
        edges.bar(x, [100 * r["observed_edges"] / r["reference_edges"] for r in rows],
                  width=.36, color=color, label=method)
        probes.bar(x, [r["sent"] / r["snapshots"] for r in rows], width=.36, color=color)
    edges.set(ylabel="Directed edges observed (%)", ylim=(0, 105))
    edges.legend(loc="lower left")
    probes.set_ylabel("Packets sent per snapshot")
    probes.set_xticks(range(len(names)), names, rotation=20, ha="right")
    fig.savefig(output)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    plotTopologyEdges(args.summary, args.output)
