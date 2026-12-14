"""Connect the published v3 measurement loop and Diamond-Miner to one emulated UDP endpoint."""

from contextlib import ExitStack
import csv
from dataclasses import replace
from functools import partial
from ipaddress import IPv4Address, IPv4Network, IPv6Address
from multiprocessing.dummy import Pool
import os
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import numpy as np
import pandas as pd
import torch
from diamond_miner.insert import insert_probe_counts
from diamond_miner.queries import GetProbesDiff, InsertLinks, InsertMDAProbes, InsertPrefixes, InsertResults
from diamond_miner.queries.query import links_table, prefixes_table, probes_table, results_table
from pych_client import ClickHouseClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "upstream" / "examples"))
from utils import measurement_runner as runner
from utils.algorithm_em import baywatch_statistical_guarantee


def json_value(value):
    if hasattr(value, "tolist"):
        return json_value(value.tolist())
    if isinstance(value, dict):
        return {k: json_value(v) for k, v in value.items()}
    if isinstance(value, set):
        return sorted(value)
    if isinstance(value, (list, tuple)):
        return [json_value(v) for v in value]
    return value


class TaggedResults:
    """Each response already carries its actual round; no database renumbering is required."""

    def __init__(self, **kwargs):
        pass

    def execute(self, client, measurement_id):
        pass


def merge_prefix_tables(left, right, *, on, how):
    """Keep the join key when a ClickHouse query returns an empty list without a schema."""
    if left.empty and on not in left:
        left = left.assign(**{on: pd.Series(dtype="object")})
    if right.empty and on not in right:
        right = right.assign(**{on: pd.Series(dtype="object")})
    return pd.merge(left, right, on=on, how=how)


def run_trial(source, target, send, seed, database, method, directory, *, topology_pair=None):
    prefix = IPv4Network(target + "/24", strict=False)
    if topology_pair is not None:
        if (source, target) != (topology_pair["source_ip"], topology_pair["target_ip"]) or not all(
            IPv4Address(a) in IPv4Network("198.19.0.0/16") for a in (source, target)
        ):
            raise ValueError("Endpoints are outside the prepared global A plan")
    elif target not in {f"198.18.{i}.2" for i in range(1, 5)} or source != target[:-1] + "1":
        raise ValueError("The scheduled transport requires a configured SEED endpoint pair")
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.set_num_threads(1)
    # Match the previous experiment's first 256 flows, then extend without replacement.
    domain = range(35000, 61000)
    rng = random.Random(seed)
    ports = rng.sample(domain, 256)
    remaining = sorted(set(domain).difference(ports))
    rng.shuffle(remaining)
    ports.extend(remaining)
    decisions = []
    rounds = []
    mid = str(uuid4())
    credentials = dict(
        base_url=database, database="default", username="default", password="", settings={"max_threads": 2}
    )
    with TemporaryDirectory(dir=directory / "scratch") as tmp, ClickHouseClient(**credentials) as db:
        config = replace(
            runner.get_config(),
            measurement_id=mid,
            output_dir=Path(tmp),
            credentials=credentials,
            prefixes=((str(prefix), "udp", range(2, 33), 6),),
            k_core=1,
            process_num=1,
            progress_log_interval=0,
            load_high_threshold=max(50, len(os.sched_getaffinity(0)) * 0.8),
            load_low_threshold=max(20, len(os.sched_getaffinity(0)) * 0.5),
        )

        def probe_round(number, config):
            plan = GetProbesDiff(round_eq=number).execute(db, mid)
            requests = []
            for row in plan:
                if row["probe_protocol"] != 17 or row["probe_dst_prefix"] != "::ffff:" + str(
                    prefix.network_address
                ):
                    raise RuntimeError(f"Plan outside measurement prefix: {row}")
                for ttl, current, previous in sorted(row["probes_per_ttl"]):
                    if not (2 <= ttl <= 32 and 0 <= previous <= len(ports) and 0 <= current <= len(ports)):
                        raise ValueError(f"Unsupported author schedule: {(ttl, current, previous)}")
                    requests.extend([ports[i], ttl] for i in range(previous, current))
            records = []
            for i in range(0, len(requests), 128):
                records.extend(send(requests[i : i + 128]))
            rounds.append(dict(number=number, plan=plan, sent=len(requests), responses=records))
            if not requests:
                return 0
            path = config.output_dir / f"results_{number}_worker_0.csv"
            with path.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(
                    (
                        "capture_timestamp",
                        "probe_protocol",
                        "probe_src_addr",
                        "probe_dst_addr",
                        "probe_src_port",
                        "probe_dst_port",
                        "probe_ttl",
                        "reply_src_addr",
                        "reply_protocol",
                        "reply_icmp_type",
                        "reply_icmp_code",
                        "round",
                    )
                )
                for r in records:
                    if r["status"] == "ttl-exceeded":
                        addr, kind, code = r["ip"], 11, 0
                    elif r["status"].startswith("icmp-2-"):
                        addr = r["sender"]
                        _, _, kind, code = r["status"].split("-")
                    else:
                        continue
                    writer.writerow(
                        (
                            r["timestamp"],
                            17,
                            "::ffff:" + source,
                            "::ffff:" + target,
                            r["port"],
                            33434,
                            r["ttl"],
                            "::ffff:" + addr,
                            1,
                            kind,
                            code,
                            number,
                        )
                    )
            return len(requests)

        def decide(row, number, finished, history):
            answer = baywatch_statistical_guarantee(row, number, finished, history)
            decisions.append(
                dict(number=number, inputs=json_value(row.to_dict()), output=json_value(answer))
            )
            return answer

        if method in ("baywatch_em", "baywatch"):
            # Keep original per-prefix decision, joins and 19-round limit. Each process owns one site.
            with ExitStack() as adapters:
                for name, value in {
                    "Pool": Pool,
                    "pd": SimpleNamespace(DataFrame=pd.DataFrame, merge=merge_prefix_tables),
                    "CorrectRound": TaggedResults,
                    "InsertLinks": partial(InsertLinks, filter_private=False),
                    "InsertPrefixes": partial(InsertPrefixes, filter_private=False),
                    "_run_probing_round": probe_round,
                    # Upstream sleeps 10 s after each worker barrier. Writes here are synchronous.
                    "time": SimpleNamespace(
                        time=time.time, sleep=lambda seconds: None if seconds == 10 else time.sleep(seconds)
                    ),
                }.items():
                    adapters.enter_context(patch.object(runner, name, value))
                runner.run_measurement(decide, config=config, pool_chunksize=500)
        elif method == "diamond_miner":
            runner.CreateTables().execute(db, mid)
            insert_probe_counts(db, mid, 1, config.prefixes)
            for number in range(1, 20):
                if number > 1:
                    InsertMDAProbes(
                        round_leq=number - 1,
                        adaptive_eps=False,
                        filter_partial=True,
                        filter_virtual=True,
                        filter_inter_round=True,
                        target_epsilon=0.05,
                    ).execute(db, mid)
                if not probe_round(number, config):
                    break
                path = config.output_dir / f"results_{number}_worker_0.csv"
                InsertResults().execute(db, mid, data=path.read_bytes())
                InsertPrefixes(filter_private=False).execute(db, mid)
                InsertLinks(filter_private=False).execute(db, mid)
        else:
            raise ValueError(method)
        if rounds[-1]["sent"]:
            raise RuntimeError(f"{method} reached its round limit with unprocessed probes ({mid})")
        link_filter = "far_ttl=near_ttl+1" if topology_pair is not None else "near_ttl=2 AND far_ttl=3"
        links = db.json(
            f"SELECT DISTINCT near_addr, far_addr FROM {links_table(mid)} "
            f"WHERE {link_filter} AND near_addr != '::' AND far_addr != '::'"
        )
        edges = sorted(
            [str(IPv6Address(r["near_addr"]).ipv4_mapped), str(IPv6Address(r["far_addr"]).ipv4_mapped)]
            for r in links
        )
        for table in (links_table, prefixes_table, probes_table, results_table):
            db.execute(f"DROP TABLE {table(mid)}")
    return dict(
        measurement_id=mid,
        rounds=rounds,
        decisions=decisions,
        edges=edges,
        probes=sum(r["sent"] for r in rounds),
        stop="empty_probe_schedule",
    )
