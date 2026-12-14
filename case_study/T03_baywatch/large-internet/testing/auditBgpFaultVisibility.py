#!/usr/bin/env python3
"""Compare on-wire lab BGP updates, RIB/FIB ground truth, and paired native probe results."""
import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import gzip
from ipaddress import IPv4Address
import json
from pathlib import Path
import struct
import tarfile

PREFIX = "198.19.251.2/32"
TESTS = {
    "partial": ("healthy", "partial_restored"),
    "zombie": ("partial_restored", "zombie_restored"),
    "leak_unselected": ("zombie_restored", "restored_unselected"),
    "leak_selected": ("preferred_healthy", "restored_selected"),
}


def read(path):
    with gzip.open(path, "rt") as stream:
        return json.load(stream)


def write_csv(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def udp_view(trial):
    samples = {}
    sent = 0
    for rnd in trial["rounds"]:
        expected = sum(
            max(0, cur - prev) for batch in rnd["plan"] for _, cur, prev in batch["probes_per_ttl"]
        )
        if expected != rnd["sent"] or expected != len(rnd["responses"]):
            raise ValueError("Incomplete capture")
        for r in rnd["responses"]:
            key = (r["ttl"], r["port"])
            # The native adaptive scheduler may revisit a flow in a later round.
            # Publish one first observation per flow and TTL, with retries counted separately.
            samples.setdefault(key, (r["status"], r["ip"] or r.get("sender")))
            sent += 1
    if sent != trial["probes"] or trial["stop"] != "empty_probe_schedule" or trial["rounds"][-1]["sent"]:
        raise ValueError("Incomplete native trial")
    return samples


def probe_comparison(old, new, destination):
    base, active = udp_view(old), udp_view(new)
    joint = base.keys() & active.keys()
    third = [k for k in joint if k[0] == 3 and base[k][0] == active[k][0] == "ttl-exceeded"]
    # At TTL 8 both legal paths have already reached the endpoint. Use only flows actually sent at both times.
    end = [k for k in joint if k[0] == 8 and base[k] == ("icmp-2-3-3", destination)]
    lost = [k for k in end if active[k] != ("icmp-2-3-3", destination)]
    old_edges = {tuple(edge) for edge in old["edges"]}
    new_edges = {tuple(edge) for edge in new["edges"]}
    return dict(
        paired_at_3=len(third),
        changed_at_3=sum(base[k][1] != active[k][1] for k in third),
        paired_healthy_dst_at_8=len(end),
        lost_dst_at_8=len(lost),
        timeouts_at_8=sum(active[k][0] == "timeout" for k in lost),
        paired_all=len(joint),
        changed_all=sum(base[k] != active[k] for k in joint),
        unpaired_all=len(set(base) ^ set(active)),
        baseline_repeat_packets=old["probes"] - len(base),
        active_repeat_packets=new["probes"] - len(active),
        edges_lost=len(old_edges - new_edges),
        edges_gained=len(new_edges - old_edges),
        probes=new["probes"],
    )


def business(rows):
    e = [s for _, size, s in rows if size == 64]
    large = [s for _, size, s in rows if size == 1200]
    if len(e) != len(large) or len(e) != len({port for port, _, _ in rows}):
        raise ValueError("Unpaired application flow sizes")
    return dict(echo_sent=len(e), echo_ok=e.count("ok"), large_echo_ok=large.count("ok"))


def updates(pcap):
    """Read complete single-segment BGP UPDATEs from the private SLL2 capture; verify no split messages."""
    rows = []
    seen = set()
    with pcap.open("rb") as stream:
        first = stream.read(24)
        endian = {b"\xd4\xc3\xb2\xa1": "<", b"\xa1\xb2\xc3\xd4": ">"}[first[:4]]
        if struct.unpack(endian + "I", first[20:24])[0] != 276:
            raise ValueError("Expected SLL2")
        while header := stream.read(16):
            sec, usec, length, _ = struct.unpack(endian + "IIII", header)
            frame = stream.read(length)
            if len(frame) != length:
                raise ValueError("Short PCAP frame")
            if frame[:2] != b"\x08\x00":
                continue
            ip = frame[20:]
            if ip[9] != 6:
                continue
            tcp = ip[(ip[0] & 15) * 4 : int.from_bytes(ip[2:4], "big")]
            sport, dport, seq = struct.unpack("!HHI", tcp[:8])
            payload = tcp[(tcp[12] >> 4) * 4 :]
            key = (ip[12:20], sport, dport, seq, payload)
            if not payload or key in seen:
                continue
            seen.add(key)
            while payload:
                if len(payload) < 19 or payload[:16] != b"\xff" * 16:
                    raise ValueError("BGP stream reassembly needed")
                size, kind = struct.unpack("!HB", payload[16:19])
                if size > len(payload) or size < 19:
                    raise ValueError("Truncated BGP message")
                msg, payload = payload[19:size], payload[size:]
                if kind != 2:
                    continue
                wd = int.from_bytes(msg[:2], "big")
                withdrawn = msg[2 : 2 + wd]
                attrs = int.from_bytes(msg[2 + wd : 4 + wd], "big")
                attributes = msg[4 + wd : 4 + wd + attrs]
                nlri = msg[4 + wd + attrs :]
                wire = b"\x20" + IPv4Address(PREFIX.split("/")[0]).packed
                if not (withdrawn or nlri):
                    continue
                if any(v and v != wire for v in (withdrawn, nlri)):
                    raise ValueError("Unexpected test NLRI")
                path = []
                while attributes:
                    flags, typ = attributes[:2]
                    width = 2 if flags & 16 else 1
                    n = int.from_bytes(attributes[2 : 2 + width], "big")
                    value = attributes[2 + width : 2 + width + n]
                    attributes = attributes[2 + width + n :]
                    if typ == 2:
                        while value:
                            st, count = value[:2]
                            value = value[2:]
                            if st != 2:
                                raise ValueError("Expected AS_SEQUENCE")
                            path.extend(struct.unpack("!" + "I" * count, value[: 4 * count]))
                            value = value[4 * count :]
                rows.append(
                    dict(
                        capture=pcap.stem,
                        utc=datetime.fromtimestamp(sec + usec / 1e6, timezone.utc).isoformat(),
                        src=str(IPv4Address(ip[12:16])),
                        dst=str(IPv4Address(ip[16:20])),
                        event="withdraw" if withdrawn else "announce",
                        prefix=PREFIX,
                        as_path=" ".join(map(str, path)),
                    )
                )
    return rows


def register(measurements, dataset, rep, label, source, trial):
    uid = trial["measurement_id"]
    if uid in measurements:
        raise ValueError("Repeated measurement UUID")
    measurements[uid] = dict(
        dataset=dataset,
        rep=rep,
        label=label,
        source=source,
        id=uid,
        probes=trial["probes"],
        rounds_with_probes=sum(r["sent"] > 0 for r in trial["rounds"]),
        edges=len(trial["edges"]),
    )


def audit_bgp(folder, tests, dataset, rows, control, unique):
    for name in ("base", "restored"):
        gate = json.loads((folder / f"{name}.json").read_text())
        if (
            not gate["passed"]
            or len(gate["directions"]) != 10
            or not all(d["passed"] for d in gate["directions"])
        ):
            raise ValueError(f"Failed {name} reachability gate")
    if len(read(folder / "cleanup.json.gz")) != 8:
        raise ValueError("Incomplete cleanup on experiment participants")
    setup = read(folder / "setup.json.gz")

    def pairpath(r, label):
        return folder / f"{r:02}-{label}.json.gz"

    advertised = updates(folder / "wire-P.pcap") + updates(folder / "wire-M.pcap")
    for row in advertised:
        row["dataset"] = dataset
    stages = set(tests) | {stage for pair in tests.values() for stage in pair}
    repetitions = sorted(int(path.name.split("-")[0]) for path in folder.glob("[0-9]*-healthy.json.gz"))
    if not repetitions or repetitions != list(range(len(repetitions))):
        raise ValueError("Incomplete sequence of repetitions")
    expected_ids = len(unique) + len(repetitions) * len(stages) * len(setup["sources"])
    seeds = set()
    for rep in repetitions:
        snapshots = {label: read(pairpath(rep, label)) for label in stages}
        seed = snapshots["healthy"]["seed"]
        if seed in seeds:
            raise ValueError("Repeated flow seed across cycles")
        seeds.add(seed)
        for label, snap in snapshots.items():
            if (snap["rep"], snap["label"], snap["seed"]) != (rep, label, seed) or set(
                snap["observations"]
            ) != set(setup["sources"]):
                raise ValueError("Missing or mislabeled vantage measurement")
            for vantage, obs in snap["observations"].items():
                register(unique, dataset, rep, label, vantage, obs["trial"])
        for event, (before, after) in tests.items():
            a, b, c = (snapshots[l] for l in (before, event, after))
            if not a["seed"] == b["seed"] == c["seed"] or not a["end"] < b["start"] < b["end"] < c["start"]:
                raise ValueError("Unmatched experiment snapshots")
            truth = b["before"]
            if any(truth[k]["fib"] != b["after"][k]["fib"] for k in truth):
                raise ValueError("FIB drift")
            if any(a["after"][k]["fib"] != c["after"][k]["fib"] for k in truth):
                raise ValueError("Failure to restore the pre-event FIB")
            cp = dict(
                dataset=dataset,
                rep=rep,
                event=event,
                start=b["start"],
                end=b["end"],
                origin_announced=PREFIX in truth["O"]["rib"],
                P_has_route=PREFIX in truth["P"]["rib"],
                M_has_route=PREFIX in truth["M"]["rib"],
                M_fib_gateway=truth["M"]["fib"][0]["gateway"],
                M_best_as_path=truth["M"]["rib"].split("BGP.as_path:", 1)[1].splitlines()[0].strip(),
                M_received_customer=PREFIX in truth["M"]["customer_received"],
                P_source_scoped_drop=bool(truth["P"]["source_scoped_fib"]),
                P_matched_prefix=truth["P"].get("matched", [{}])[0].get("dst", ""),
            )
            if cp["P_source_scoped_drop"] != (event == "partial"):
                raise ValueError("Unexpected source-specific FIB")
            if event == "partial":
                if any(truth[k]["fib"] != a["after"][k]["fib"] for k in truth):
                    raise ValueError("Ordinary next-hop change during source-specific fault")
            if event.startswith("leak"):
                ads = [
                    r
                    for r in advertised
                    if r["capture"] == "wire-M"
                    and r["as_path"] == "64514 64513 64515 64516"
                    and r["event"] == "announce"
                    and r["src"] == setup["ingress"]["C"]
                    and a["end"] <= r["utc"] <= b["end"]
                ]
                best = "C" if event == "leak_selected" else "A"
                expected_path = "64514 64513 64515 64516" if best == "C" else "64513 64515 64516"
                if (
                    not ads
                    or not cp["M_received_customer"]
                    or cp["M_best_as_path"] != expected_path
                    or cp["M_fib_gateway"] != setup["ingress"][best]
                ):
                    raise ValueError("Missing customer announcement")
            if event == "zombie":
                originwd = [
                    r
                    for r in advertised
                    if r["capture"] == "wire-P"
                    and r["event"] == "withdraw"
                    and r["src"] == origin_ip(folder)
                    and a["end"] <= r["utc"] <= b["end"]
                ]
                mwd = [
                    r
                    for r in advertised
                    if r["capture"] == "wire-M"
                    and r["event"] == "withdraw"
                    and r["src"] == setup["ingress"]["A"]
                    and a["end"] <= r["utc"] <= b["end"]
                ]
                post = read(pairpath(rep, "withdraw_converged"))
                if (
                    not originwd
                    or mwd
                    or cp["P_has_route"]
                    or cp["origin_announced"]
                    or not cp["M_has_route"]
                    or post["M"]["fib"]
                    or not any(
                        r["capture"] == "wire-M"
                        and r["event"] == "withdraw"
                        and r["src"] == setup["ingress"]["A"]
                        and b["end"] <= r["utc"] <= c["start"]
                        for r in advertised
                    )
                    or (dataset == "covering" and cp["P_matched_prefix"] != "198.19.251.0/30")
                ):
                    raise ValueError("Missing withdrawal/retention evidence")
            control.append(cp)
            for vantage in setup["sources"]:
                aobs, bobs, cobs = (s["observations"][vantage] for s in (a, b, c))
                for ref in (aobs, cobs):
                    biz = business(ref["echo"])
                    if biz["echo_ok"] != 24 or biz["large_echo_ok"] != 24:
                        raise ValueError("Unhealthy baseline/restored business probes")
                for tag, obs in (("event", bobs), ("restored", cobs)):
                    rows.append(
                        dict(
                            dataset=dataset,
                            rep=rep,
                            event=event,
                            phase=tag,
                            source=vantage,
                            **probe_comparison(aobs["trial"], obs["trial"], setup["prefix"].split("/")[0]),
                            **business(obs["echo"]),
                        )
                    )
    if len(unique) != expected_ids:
        raise ValueError("Unexpected count of unique BGP experiment snapshots")
    return advertised


def run(args):
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    rows, control, unique = [], [], {}
    advertised = audit_bgp(args.directory, TESTS, "bgp", rows, control, unique)
    if args.covering_run:
        advertised.extend(
            audit_bgp(
                args.covering_run,
                {"zombie": ("healthy", "zombie_restored")},
                "covering",
                rows,
                control,
                unique,
            )
        )
    write_csv(out / "bgp-updates.csv", sorted(advertised, key=lambda r: r["utc"]))
    archived = args.wcmp_archive
    with tarfile.open(archived) as archive:

        def wcmp_snapshot(name):
            return json.loads(gzip.decompress(archive.extractfile(name + ".json.gz").read()))

        previous = wcmp_snapshot("setup")
        policy_pairs = []
        for rep in range(previous["repetitions"]):
            for name in ("baseline", *previous["events"], *(e + "-restored" for e in previous["events"])):
                snap = wcmp_snapshot(f"{rep:02}-{name}")
                register(unique, "wcmp", rep, name, "S", snap["bootstrap"])
            error, planned = (
                wcmp_snapshot(f"{rep:02}-{name}") for name in ("weight_error", "planned_weight")
            )
            if error["seed"] != planned["seed"]:
                raise ValueError("Unmatched policy controls")
            policy_pairs.append(
                dict(
                    rep=rep,
                    **probe_comparison(error["bootstrap"], planned["bootstrap"], previous["target_ip"]),
                )
            )
            for event in previous["events"]:
                timeline = wcmp_snapshot(f"{rep:02}-{event}-event")
                base = wcmp_snapshot(f"{rep:02}-{timeline['before']}")
                for phase, label in (("event", event), ("restored", event + "-restored")):
                    snap = wcmp_snapshot(f"{rep:02}-{label}")
                    rows.append(
                        dict(
                            dataset="wcmp",
                            rep=rep,
                            event=event,
                            phase=phase,
                            source="S",
                            **probe_comparison(base["bootstrap"], snap["bootstrap"], previous["target_ip"]),
                            **business(snap["echoes"]),
                        )
                    )
    write_csv(out / "planned-vs-error.csv", policy_pairs)
    write_csv(
        out / "measurements.csv",
        sorted(unique.values(), key=lambda r: (r["dataset"], r["rep"], r["label"], r["source"])),
    )
    write_csv(out / "control-truth.csv", control)
    write_csv(out / "paired-observations.csv", rows)
    groups = {}
    for row in rows:
        key = tuple(row[k] for k in ("dataset", "event", "phase", "source"))
        group = groups.setdefault(key, Counter())
        group["repetitions"] += 1
        group.update({k: v for k, v in row.items() if isinstance(v, int) and k != "rep"})
    headers = ("dataset", "event", "phase", "source")
    write_csv(out / "summary.csv", [dict(**dict(zip(headers, k)), **v) for k, v in groups.items()])


def origin_ip(folder):
    initial = read(folder / "initial-control.json.gz")
    return initial["P"]["fib"][0]["gateway"]


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("wcmp_archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--covering-run", type=Path)
    run(p.parse_args())
