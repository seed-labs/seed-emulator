"""Budget a two-TTL BayWatch experiment using observations from a supplied probe callback.

The collector owns the network I/O and flow order. This module returns JSON-compatible
measurements, estimated successor distributions, and witnesses for the next snapshot.
"""

from collections import Counter, defaultdict
from itertools import islice
from math import ceil, log, log1p


def estimateBudget(rows, confidence=0.95, prior=None, distribution_fit=None):
    """Estimate a cumulative random-flow budget from two-hop rows and an optional previous estimate.

    confidence sets the target for the observed successors of one parent under the fitted
    model. Witnesses establish support but their deliberately biased counts are excluded.
    An optional prior supplies the conditional distribution of each previously seen parent.
    """
    supported = defaultdict(set)
    counts = defaultdict(Counter)
    random_flows = sum(row["purpose"] != "witness" for row in rows)
    for row in rows:
        parent, child = row["path"]
        if parent is None or child is None:
            continue
        supported[parent].add(child)
        if row["purpose"] != "witness":
            counts[parent][child] += 1

    conditional = {}
    parent_reach = {}
    budgets = {}
    for parent, children in sorted(supported.items()):
        old = (prior or {}).get(parent, {})
        hits = sum(counts[parent].values())
        fitted_counts = counts[parent]
        if distribution_fit and hits:
            fitted_counts = {ip: p*hits for ip,p in distribution_fit(counts[parent]).items()}
        # Dirichlet(1/2, ..., 1/2) on the observed support. Eight effective observations
        # carry forward the previous proportions after the witness checks have succeeded.
        mass = {child: fitted_counts.get(child, 0) + 0.5 + 8.0 * old.get(child, 0.0)
                for child in sorted(children)}
        total_mass = sum(mass.values())
        probabilities = {child: value / total_mass for child, value in mass.items()}
        conditional[parent] = probabilities
        reach = hits / random_flows if random_flows else 0.0
        parent_reach[parent] = reach
        p_min = min(probabilities.values())
        # cal_m_k in the pinned implementation assigns epsilon/k per known successor
        # and uses a floor of six probes for a single observed successor.
        conditional_budget = (6 if len(children) == 1 else
                              ceil(log((1 - confidence) / len(children)) / log1p(-p_min)))
        budgets[parent] = ceil(conditional_budget / reach) if reach else None
    target = max(budgets.values()) if budgets and None not in budgets.values() else None
    return {"conditional": conditional, "parent_reach": parent_reach, "budgets": budgets,
            "target_random_flows": target, "random_flows": random_flows}


def monitorSnapshot(measure, fresh_ports, previous=None, *, pilot=24, explore=6,
                    cap=128, confidence=0.95, distribution_fit=None):
    """Measure two TTLs per source port and return a snapshot usable as previous on the next call.

    measure(ports) must return one ordered [parent, child] reply pair per port, with None
    for a timeout. fresh_ports supplies at least cap distinct shuffled ports (old witness
    ports may occur). pilot is the cold-start random sample, explore is the random sample
    following witness validation, cap limits all flows, and confidence controls the budget.
    previous=None reproduces independent cold-start measurement at each snapshot.
    """
    if not 1 <= explore <= pilot <= cap or not 0 < confidence < 1:
        raise ValueError("Require 1 <= explore <= pilot <= cap and 0 < confidence < 1")
    candidates = list(fresh_ports)
    if len(set(candidates)) != len(candidates) or len(candidates) < cap:
        raise ValueError("Supply at least cap distinct source ports")

    rows = []

    def recordBatch(ports, purpose):
        """Call measure for ports and append ordered two-TTL rows with this purpose."""
        if not ports:
            return []
        responses = list(measure(ports))
        if len(responses) != len(ports):
            raise ValueError("Missing callback rows: represent unanswered TTLs by None")
        batch = []
        for port, path in zip(ports, responses):
            if len(path) != 2 or not all(value is None or isinstance(value, str) for value in path):
                raise ValueError("Each probe flow needs exactly two IP replies or None")
            batch.append({"flow": port, "path": list(path), "purpose": purpose})
        rows.extend(batch)
        return batch

    old_witnesses = previous["witnesses"] if previous else []
    expected = {w["flow"]: tuple(w["path"]) for w in old_witnesses}
    if len(expected) + explore > cap:
        raise ValueError("Witness validation and exploration exceed the flow cap")
    ordered_ports = (port for port in candidates if port not in expected)

    mode = "bootstrap"
    fallback_reason = None
    prior = None
    if expected:
        checked = recordBatch(list(expected), "witness")
        extra = recordBatch(list(islice(ordered_ports, explore)), "explore")
        known_edges = set(expected.values())
        if any(tuple(row["path"]) != expected[row["flow"]] for row in checked):
            fallback_reason = "witness_changed_or_missing"
        elif any(None not in row["path"] and tuple(row["path"]) not in known_edges for row in extra):
            fallback_reason = "new_edge"
        mode = "fallback" if fallback_reason else "predictive"
        if mode == "predictive":
            prior = previous["estimate"]["conditional"]

    if mode != "predictive":
        n_random = sum(row["purpose"] != "witness" for row in rows)
        n_pilot = min(pilot - n_random, cap - len(rows))
        recordBatch(list(islice(ordered_ports, n_pilot)), "pilot")

    estimate = estimateBudget(rows, confidence, prior, distribution_fit)
    while mode != "predictive" and len(rows) < cap:
        target = estimate["target_random_flows"]
        required = cap if target is None else target - estimate["random_flows"]
        if required <= 0:
            break
        next_count = min(required, cap - len(rows))
        recordBatch(list(islice(ordered_ports, next_count)), "adaptive")
        estimate = estimateBudget(rows, confidence, prior, distribution_fit)

    representatives = {}
    for row in rows:
        edge = tuple(row["path"])
        if None not in edge:
            representatives.setdefault(edge, row["flow"])
    witnesses = [{"flow": port, "path": list(edge)} for edge, port in sorted(representatives.items())]
    return {"mode": mode, "fallback_reason": fallback_reason, "rows": rows,
            "edges": [w["path"] for w in witnesses], "witnesses": witnesses,
            "flow_count": len(rows), "probes": 2 * len(rows), "estimate": estimate,
            "parameters": {"pilot": pilot, "explore": explore, "cap": cap,
                           "confidence": confidence}}
