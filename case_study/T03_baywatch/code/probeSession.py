"""Run the BayWatch probe worker on a selected SEED node over a JSON-lines pipe."""

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess


@contextmanager
def openProbeSession(
    command, source, target, *, terminal=False, target_port=33434, first_ttl=1, scheduled=False
):
    """Start Python under command with the two endpoint addresses and yield an ordered batch reader."""
    with subprocess.Popen(
        [
            *command,
            "python3",
            "-u",
            "-c",
            Path(__file__).with_name("probeTransition.py").read_text(),
            source,
            target,
            "--target-port",
            str(target_port),
            "--first-ttl",
            str(first_ttl),
            *(["--scheduled"] if scheduled else []),
            *(["--terminal"] if terminal else []),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        bufsize=1,
    ) as proc:

        def measurePorts(ports):
            """Return the raw ICMP results for the UDP source ports in order."""
            proc.stdin.write(json.dumps(ports) + "\n")
            proc.stdin.flush()
            reply = proc.stdout.readline()
            if not reply:
                raise RuntimeError("Source probe exited before returning its batch")
            records = json.loads(reply)
            returned = (
                [[r["port"], r["ttl"]] for r in records] if scheduled else [r["port"] for r in records]
            )
            if returned != ports:
                raise RuntimeError("Response batch differs from requested source ports")
            return records

        try:
            yield measurePorts
        finally:
            proc.stdin.close()
