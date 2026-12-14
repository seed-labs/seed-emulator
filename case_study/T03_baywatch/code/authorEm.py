"""Load the unmodified BayWatch EM estimator without its database and model dependencies."""
import ast
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

UPSTREAM = Path(__file__).resolve().parents[1] / "upstream"
REVISION = "05dd244883386545a0c6c940a20784540567659b"
SOURCE = Path("examples/utils/algorithm_em.py")
DIGEST = "4da712c68456ef189adac5226f66ae69a5c18557fbf37a8c262d60744e2a5944"
FUNCTION = "em_estimate_layers_full"
EM_PARAMETERS = {"num_iters": 10, "alpha": 1e-10, "noise_scale": 0.0}


def loadEstimator(checkout=UPSTREAM):
    """Load the NumPy-only upstream function from the verified file in checkout."""
    path = checkout / SOURCE
    source = path.read_bytes()
    if sha256(source).hexdigest() != DIGEST:
        raise ValueError(f"Unexpected {SOURCE} SHA-256, expected the file from {REVISION}")
    selected, = (node for node in ast.parse(source, filename=str(path)).body
                 if isinstance(node, ast.FunctionDef) and node.name == FUNCTION)
    function_module = ast.Module(body=[selected], type_ignores=[])
    namespace = {}
    exec(compile(function_module, str(path), "exec"), namespace)
    return namespace[FUNCTION]


def fitPhase(sample, estimator):
    """Fit one transition per observed parent using complete flow pairs from sample."""
    children = defaultdict(list)
    missing = Counter()
    for row in sample["records"]:
        first, second = row["hops"]
        if any(h["status"] != "ttl-exceeded" or not h["ip"] for h in (first, second)):
            missing[(first["status"], second["status"])] += 1
            continue
        children[first["ip"]].append(second["ip"])
    estimates = []
    for parent, replies in sorted(children.items()):
        counts = Counter(replies)
        states = sorted(counts)
        state_ids = {ip: i for i, ip in enumerate(states)}
        n = len(states)
        # The upstream routine observes only terminal-state indices. Partitioning
        # by a known parent makes its sole transition row the conditional LBR.
        _, matrices = estimator(
            initial_distribution=[1.0],
            initial_matrices=[[[1.0 / n] * n]],
            num_state_per_layer=[1, n],
            y=[state_ids[ip] for ip in replies],
            **EM_PARAMETERS,
        )
        probabilities = np.asarray(matrices[0][0])
        if (len(probabilities) != n or not np.isfinite(probabilities).all()
                or not (probabilities >= 0).all() or not np.isclose(probabilities.sum(), 1.0)):
            raise ValueError(f"Invalid upstream transition probabilities for {parent}")
        estimates.append({
            "parent_ip": parent,
            "complete_pairs": len(replies),
            "successors": [
                {"ip": ip, "response_pairs": counts[ip], "probability": float(p)}
                for ip, p in zip(states, probabilities)
            ],
        })
    return {
        **{key: value for key, value in sample.items() if key != "records"},
        "audited_pairs": len(sample["records"]),
        "complete_pairs": sum(map(len, children.values())),
        "excluded_pairs": sum(missing.values()),
        "excluded_status_pairs": [
            {"ttl1": a, "ttl2": b, "count": count} for (a, b), count in sorted(missing.items())
        ],
        "transitions": estimates,
    }


def writeReport(checkout, audit, output):
    """Fit the verified checkout to each batch in audit and save the JSON to output."""
    if audit.resolve() == output.resolve():
        raise ValueError("The output path must differ from the input audit")
    source = audit.read_bytes()
    estimator = loadEstimator(checkout)
    report = {
        "function": FUNCTION,
        "upstream_revision": REVISION,
        "source_path": str(SOURCE),
        "source_sha256": DIGEST,
        "audit_sha256": sha256(source).hexdigest(),
        "numpy_version": np.__version__,
        "method": {
            "H": 1, **EM_PARAMETERS,
            "initial_distribution": [1.0],
            "initial_transition": "uniform over observed successors of each responding parent",
            "observations": "terminal reply IPs of complete same-flow TTL1/TTL2 pairs",
            "probability": "conditional on parent and complete replies, support observed within each batch",
        },
        "phases": [fitPhase(sample, estimator) for sample in json.loads(source)],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
