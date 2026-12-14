#!/usr/bin/env python3
"""Plot the fitted successor probabilities for each responding parent in one experiment."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


def plotTransition(report, output):
    """Read a single audit phase from report and save the two-TTL probabilities at output."""
    phase, = json.loads(report.read_text())["phases"]
    labels, probabilities = [], []
    for parent in phase["transitions"]:
        for child in parent["successors"]:
            labels.append(f"{parent['parent_ip']} → {child['ip']}")
            probabilities.append(child["probability"])
    fig, ax = plt.subplots(figsize=(7, max(2.6, 1.8 + 0.4 * len(labels))), layout="constrained")
    ax.barh(labels, probabilities, color="#386b83")
    if not labels:
        ax.text(.5, .5, "No complete TTL pairs", ha="center", transform=ax.transAxes)
    ax.set(xlim=(0, 1), xlabel="Successor probability given the responding parent",
           title=f"Complete TTL pairs: {phase['complete_pairs']} / {phase['audited_pairs']}")
    fig.savefig(output)
    plt.close(fig)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    plotTransition(args.report, args.output)
