"""Adjust delay on the existing SEED netem qdisc of a case-selected interface."""
import subprocess


def addDelayArguments(parser):
    """Add the common tc action and delay options to a scale-specific parser."""
    parser.add_argument("action", choices=("show", "set", "reset"))
    parser.add_argument("--delay-ms", type=int, help="egress delay in whole milliseconds for set")


def readDelay(parser, args):
    """Validate action arguments and return the requested delay or None for show."""
    if args.action == "set":
        if args.delay_ms is None or args.delay_ms < 0:
            parser.error("set requires a non-negative --delay-ms")
        return args.delay_ms
    if args.delay_ms is not None:
        parser.error("--delay-ms applies only to set")
    return 0 if args.action == "reset" else None


def configureDelay(command, interface, delay):
    """Set delay in ms using the case exec command, then print the interface's qdisc state."""
    if delay is not None:
        subprocess.run([*command, "tc", "qdisc", "change", "dev", interface, "parent", "1:",
                        "handle", "10:", "netem", "delay", f"{delay}ms"], check=True)
    subprocess.run([*command, "tc", "-j", "qdisc", "show", "dev", interface], check=True)
