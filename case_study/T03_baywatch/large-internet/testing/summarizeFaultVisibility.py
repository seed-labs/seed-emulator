#!/usr/bin/env python3
"""Compare paired T03 fault snapshots with healthy baselines and plot fault visibility by signal."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

from plotAuthorExperiments import audit, read, write_csv
import matplotlib.pyplot as plt
from matplotlib.colors import LinearSegmentedColormap

EVENTS = {
    "equal": ("no_change", "withdrawal", "weight_error", "return_switch", "route_mtu"),
    "primary": ("standby_failure",),
    "rare": ("rare_withdrawal",),
}
THRESHOLD = 0.10


def readObservations(snap):
    """Index categorical replies by TTL and flow, preserving missing replies and packet types."""
    trial = snap["bootstrap"]
    edges, _, _ = audit(trial)
    responders = set()
    packets = {}
    outcomes = {}
    for r in trial["rounds"]:
        for obs in r["responses"]:
            address = obs["ip"] or obs.get("sender")
            if address:
                responders.add((obs["ttl"], address))
            key = (obs["ttl"], obs["port"])
            if key in packets:
                raise ValueError(f"Repeated TTL and flow ID {key}")
            packets[key] = (obs["status"], address)
            if obs["ttl"] == 3:
                outcomes[obs["port"]] = obs["ip"] if obs["status"] == "ttl-exceeded" else obs["status"]
    return edges, responders, outcomes, packets


def compareSnapshots(base, snap):
    """Compute packet, edge, distribution and independent canary observations on paired seeds."""
    b_edges, b_all, b_ports, b_packets = readObservations(base)
    edges, all_ttls, ports, packets = readObservations(snap)
    if base["seed"] != snap["seed"] or not ports or not b_ports:
        raise ValueError("A paired seed and branch-hop observations are required")
    counts, old = Counter(ports.values()), Counter(b_ports.values())
    tv = sum(abs(counts[v] / len(ports) - old[v] / len(b_ports)) for v in counts.keys() | old.keys()) / 2
    # Apply the previous 10% witness threshold to actual branches. Track missing replies separately.
    b_missing = {p for p, v in b_ports.items() if (3, v) not in b_all}
    missing = {p for p, v in ports.items() if (3, v) not in all_ttls}
    common_ports = ports.keys() & b_ports.keys()
    comparable = common_ports - (missing | b_missing)
    switched = sum(ports[p] != b_ports[p] for p in comparable)
    branch_change = switched / len(comparable) if comparable else None
    paired_packets = packets.keys() & b_packets.keys()
    changed_replies = sum(packets[p] != b_packets[p] for p in paired_packets)
    unpaired_packets = len(packets.keys() ^ b_packets.keys())
    status = Counter((size, outcome) for _, size, outcome in snap["traffic"]["echo"])
    reverse = {obs["ip"] for obs in snap["traffic"]["reverse"]}
    old_reverse = {obs["ip"] for obs in base["traffic"]["reverse"]}
    edge_signal = edges != b_edges
    return dict(
        repetition=snap["repetition"],
        layout=snap["layout"],
        event=snap["name"],
        seed=snap["seed"],
        probes=snap["bootstrap"]["probes"],
        seen_edges=len(edges),
        base_edges=len(b_edges),
        rare_baseline_witnesses=len(base["traffic"].get("rare_witnesses", [])),
        rare_baseline_hits=(
            sum(v == base["fib"]["ingress"][0]["nexthops"][1]["gateway"] for v in b_ports.values())
            if snap["layout"] == "rare"
            else None
        ),
        edge_change=int(edge_signal),
        all_ttl_address_change=int(all_ttls != b_all),
        paired_packets=len(paired_packets),
        changed_replies=changed_replies,
        unpaired_packets=unpaired_packets,
        baseline_ttl3_flows=len(b_ports),
        event_ttl3_flows=len(ports),
        paired_flows=len(common_ports),
        comparable=len(comparable),
        switched=switched,
        missing=len(missing),
        baseline_missing=len(b_missing),
        ttl3_tv=tv,
        switch_fraction=branch_change,
        forward_rule=int(
            edge_signal or tv >= THRESHOLD or (branch_change is not None and branch_change >= THRESHOLD)
        ),
        reverse_change=int(reverse != old_reverse),
        reverse_hops=" ".join(str(v) for v in reverse),
        small_ok=status[64, "ok"],
        large_ok=status[1200, "ok"],
        large_emsgsize=status[1200, "EMSGSIZE"],
        n_small=sum(n for (size, _), n in status.items() if size == 64),
        n_large=sum(n for (size, _), n in status.items() if size == 1200),
        standby_ok=int(snap["traffic"]["standby"]["ok"]),
        fib_changed=int(base["fib"] != snap["fib"]),
        started=snap["started"],
        snap_start=snap["snap_start"],
        snap_end=snap["snap_end"],
    )


def plotVisibility(groups, output):
    """Compare per-event response frequencies; annotate counts so a zero remains interpretable."""
    names = {
        "no_change": "No change",
        "withdrawal": "Active branch withdrawal",
        "weight_error": "WCMP weight error",
        "return_switch": "Reverse route switch",
        "route_mtu": "Route MTU too small",
        "standby_failure": "Standby route failure",
        "rare_withdrawal": "Rare active branch withdrawal",
    }
    events = [(layout, e) for layout, cases in EVENTS.items() for e in cases if (layout, e) in groups]
    labels = [names[e] for _, e in events]
    columns = [
        "Forward\nedges",
        "Forward\n10% rule",
        "Reverse\nhop",
        "1,200-byte DF\necho failure",
        "Standby\nping failure",
    ]
    fig, ax = plt.subplots(figsize=(9.4, 4.3), layout="constrained")
    fractions, counts = [], []
    for key in events:
        rows = groups[key]
        hits = [
            sum(r["edge_change"] for r in rows),
            sum(r["forward_rule"] for r in rows),
            sum(r["reverse_change"] for r in rows),
            sum(r["large_ok"] < r["n_large"] * 0.9 for r in rows),
            sum(not r["standby_ok"] for r in rows),
        ]
        fractions.append([h / len(rows) for h in hits])
        counts.append([f"{h}/{len(rows)}" for h in hits])
    cmap = LinearSegmentedColormap.from_list("detection", ["#edf2f3", "#085564"])
    ax.imshow(fractions, vmin=0, vmax=1, cmap=cmap, aspect="auto")
    for i, row in enumerate(counts):
        for j, label in enumerate(row):
            ax.text(
                j, i, label, ha="center", va="center", color="white" if fractions[i][j] > 0.5 else "#273c44"
            )
    ax.set(xticks=range(len(columns)), xticklabels=columns, yticks=range(len(labels)), yticklabels=labels)
    ax.tick_params(axis="both", length=0, pad=6)
    ax.xaxis.tick_top()
    for spine in ax.spines.values():
        spine.set_visible(False)
    fig.savefig(output / "fault-visibility.pdf")
    plt.close(fig)


def budgetVisibility(base, event):
    """Replay nested prefixes of real paired TTL-2/3 flows, without changing the native measurements."""

    def flowEdges(snapshot):
        by_port = defaultdict(dict)
        order = []
        for rnd in snapshot["bootstrap"]["rounds"]:
            for obs in rnd["responses"]:
                ttl, port = obs["ttl"], obs["port"]
                if ttl == 3:
                    order.append(port)
                if ttl in (2, 3) and obs["status"] == "ttl-exceeded":
                    by_port[port][ttl] = obs["ip"]
        return order, {port: (h[2], h[3]) for port, h in by_port.items() if 2 in h and 3 in h}

    order, healthy = flowEdges(base)
    event_order, withdrawn = flowEdges(event)
    rare = base["fib"]["ingress"][0]["nexthops"][1]["gateway"]
    rows = []
    for budget in (6, 32, 64, 128, 256, 500):
        selected = order[:budget]
        if len(selected) != budget or selected != event_order[:budget]:
            continue
        old = {healthy[p] for p in selected if p in healthy}
        new = {withdrawn[p] for p in selected if p in withdrawn}
        rows.append(
            dict(
                repetition=base["repetition"],
                flows=budget,
                healthy_rare_seen=int(any(edge[1] == rare for edge in old)),
                withdrawal_visible=int(old != new),
            )
        )
    return rows


def summarizeEvents(directory, output, rare_directory=None):
    """Read every completed repetition from directory, verify controls and write both tables into output."""
    records = []
    budget_trials = []
    inputs = [directory] if rare_directory is None else [directory, rare_directory]
    paths = [path for folder in inputs for path in sorted(folder.glob("*-baseline.json.gz"))]
    for path in paths:
        base = read(path)
        folder = path.parent
        prefix = path.name.removesuffix("-baseline.json.gz")
        for event in (*EVENTS[base["layout"]], "recovered"):
            snap = read(folder / f"{prefix}-{event}.json.gz")
            row = compareSnapshots(base, snap)
            if event == "rare_withdrawal":
                budget_trials.extend(budgetVisibility(base, snap))
            if bool(row["fib_changed"]) != (event not in ("no_change", "recovered")):
                raise ValueError(f"Fault truth mismatch at {prefix}-{event}")
            if event != "recovered":
                restoration = read(folder / f"{prefix}-{event}-restored.json.gz")
                if restoration["fib"] != base["fib"] or not all(
                    s == "ok" for _, _, s in restoration["traffic"]["echo"]
                ):
                    raise ValueError(f"Failed restoration at {prefix}-{event}")
            records.append(row)
    if not records:
        raise ValueError("No completed measurements")
    pairs = {(r["layout"], r["repetition"]) for r in records}
    if {i for layout, i in pairs if layout == "equal"} != {i for layout, i in pairs if layout == "primary"}:
        raise ValueError("Missing equal or primary baseline")
    if rare_directory is not None and not any(layout == "rare" for layout, _ in pairs):
        raise ValueError("No rare branch baselines")
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output / "fault-trials.csv", records)
    summary = []
    groups = defaultdict(list)
    for row in records:
        groups[row["layout"], row["event"]].append(row)
    for (layout, event), rows in groups.items():
        switch_fractions = [r["switch_fraction"] for r in rows if r["switch_fraction"] is not None]
        summary.append(
            dict(
                layout=layout,
                event=event,
                trials=len(rows),
                fib_changes=sum(r["fib_changed"] for r in rows),
                edge_detections=sum(r["edge_change"] for r in rows),
                all_ttl_address_changes=sum(r["all_ttl_address_change"] for r in rows),
                paired_packets=sum(r["paired_packets"] for r in rows),
                changed_replies=sum(r["changed_replies"] for r in rows),
                unpaired_packets=sum(r["unpaired_packets"] for r in rows),
                forward_rule_detections=sum(r["forward_rule"] for r in rows),
                mean_ttl3_tv=mean(r["ttl3_tv"] for r in rows),
                mean_switch_fraction=mean(switch_fractions) if switch_fractions else None,
                reverse_changes=sum(r["reverse_change"] for r in rows),
                standby_failures=sum(not r["standby_ok"] for r in rows),
                small_ok=sum(r["small_ok"] for r in rows),
                small_sent=sum(r["n_small"] for r in rows),
                large_ok=sum(r["large_ok"] for r in rows),
                large_sent=sum(r["n_large"] for r in rows),
                large_emsgsize=sum(r["large_emsgsize"] for r in rows),
            )
        )
    write_csv(output / "fault-summary.csv", summary)
    if budget_trials:
        totals = []
        for budget in sorted({r["flows"] for r in budget_trials}):
            rows = [r for r in budget_trials if r["flows"] == budget]
            totals.append(
                dict(
                    flows=budget,
                    trials=len(rows),
                    healthy_rare_seen=sum(r["healthy_rare_seen"] for r in rows),
                    withdrawal_visible=sum(r["withdrawal_visible"] for r in rows),
                )
            )
        write_csv(output / "rare-budget.csv", totals)
    plotVisibility(groups, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rare", type=Path, help="Optional second directory from --rare-withdrawal")
    args = parser.parse_args()
    summarizeEvents(args.directory, args.output, args.rare)
