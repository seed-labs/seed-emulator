"""Configure interface link properties and shared network bandwidth."""
from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

import yaml

from seedemu.core import Emulator, Interface, Layer, Network, Node


TrafficControlFileTemplates: dict[str, str] = {}

# Preserve Bash expansions and Docker's {{.State.Pid}} template verbatim.
# The script is shared by all deployments. Only networks.yaml contains topology data.
TrafficControlFileTemplates["host_tc_script"] = r"""#!/usr/bin/env bash
# Generated for a local Docker host. Run after docker compose up -d.
set -euo pipefail
mode=${1:-apply}
case "$mode" in
    apply|clean) ;;
    *) echo "Usage: $0 [apply|clean]" >&2; exit 2 ;;
esac

# Read all networks before changing any queues. Each tab-separated row contains
# the IFB, capacity and one (container, MAC, class) triple per source port.
read_networks() {
    python3 -I - "$1" <<'PY'
import sys
import yaml

with open(sys.argv[1], encoding="utf-8") as source:
    networks = yaml.safe_load(source)["networks"]

for network in networks:
    if not network["ports"]:
        continue
    capacity = network["bandwidth_bps"]
    if type(capacity) is not int or capacity < 0:
        sys.exit("bandwidth_bps must be a non-negative integer")
    fields = [network["ifb"], str(capacity)]
    for port in network["ports"]:
        fields.extend([port["container"], port["mac"], port["class"]])
    if not all(isinstance(field, str) and field and not any(c.isspace() for c in field)
               for field in fields):
        sys.exit("Invalid IFB or port in networks.yaml")
    print(*fields, sep="\t")
PY
}

# Identify the host end by the live container's peer link index, not by ethN.
host_port() {
    local container=$1 mac=$2 pid index
    pid=$(docker inspect --type container -f '{{.State.Pid}}' "$container")
    [[ "$pid" -gt 0 ]] || { echo "$container is not running" >&2; return 1; }
    index=$(nsenter -t "$pid" -n ip -j link show |
        jq -er --arg mac "$mac" '.[] | select(.address == $mac) | .link_index')
    ip -j link show type veth |
        jq -er --argjson index "$index" '.[] | select(.ifindex == $index) | .ifname'
}

# Only remove redirects pointing at our own IFB. Never flush a host interface.
remove_network() {
    local ifb=$1 dev pref
    [[ -e "/sys/class/net/$ifb" ]] || return 0
    [[ "$(cat "/sys/class/net/$ifb/ifalias")" == "seedemu:$ifb" ]] || {
        echo "Refusing to replace unrelated device $ifb" >&2
        return 1
    }
    while read -r dev; do
        [[ -e "/sys/class/net/$dev" ]] || continue
        pref=$(tc -j filter show dev "$dev" ingress |
            jq -r --arg ifb "$ifb" '.[] | select(.kind == "matchall" and
                (.pref == 49150 or .pref == 49151) and
                any(.options.actions[]?; .to_dev == $ifb)) | .pref')
        [[ -n "$pref" ]] || continue
        tc filter del dev "$dev" ingress protocol all pref "$pref" matchall
        # 49151 marks a clsact we created, 49150 a preexisting one.
        if [[ "$pref" == 49151 && -z "$(tc filter show dev "$dev" ingress)" &&
              -z "$(tc filter show dev "$dev" egress)" ]]; then
            tc qdisc del dev "$dev" clsact
        fi
    done < <(tc -j filter show dev "$ifb" parent 1: | jq -r '.[].options.indev // empty')
    ip link del "$ifb"
}

shape_network() {
    local ifb=$1 capacity=$2
    shift 2
    local -a ports=() ids=()
    local dev i share pref
    if [[ "$mode" == clean || "$capacity" == 0 ]]; then
        remove_network "$ifb"
        return
    fi
    while (( $# )); do
        dev=$(host_port "$1" "$2") || {
            echo "Cannot resolve $1 / $2 to a local veth" >&2
            exit 1
        }
        ports+=("$dev")
        ids+=("$3")
        shift 3
    done
    share=$((capacity / ${#ports[@]}))
    (( share >= 8 )) || { echo "HTB requires at least 8 bit/s per class" >&2; exit 1; }
    remove_network "$ifb"
    ip link add "$ifb" type ifb
    ip link set "$ifb" alias "seedemu:$ifb"
    trap 'remove_network "$ifb"' ERR
    ip link set "$ifb" up
    tc qdisc add dev "$ifb" root handle 1: htb default 10
    tc class add dev "$ifb" parent 1: classid 1:1 htb \
        rate "${capacity}bit" ceil "${capacity}bit" quantum 1514
    for i in "${!ports[@]}"; do
        dev=${ports[i]}
        tc class add dev "$ifb" parent 1:1 classid "${ids[i]}" htb \
            rate "${share}bit" ceil "${capacity}bit" prio 0 quantum 1514
        tc filter add dev "$ifb" parent 1: protocol all pref "$((i + 1))" \
            flower indev "$dev" classid "${ids[i]}"
    done
    for dev in "${ports[@]}"; do
        pref=49150
        if ! tc qdisc show dev "$dev" | grep -q 'qdisc clsact '; then
            tc qdisc add dev "$dev" clsact
            pref=49151
        fi
        tc filter add dev "$dev" ingress protocol all pref "$pref" matchall \
            action mirred egress redirect dev "$ifb"
    done
    trap - ERR
    echo "$ifb: ${capacity} bit/s shared by ${ports[*]}"
}

# Resolve the file relative to this script, regardless of the caller's directory.
config="$(dirname -- "${BASH_SOURCE[0]}")/networks.yaml"
rows=$(read_networks "$config")
while IFS=$'\t' read -r -a fields; do
    (( ${#fields[@]} )) || continue
    shape_network "${fields[@]}"
done <<< "$rows"
"""


class TrafficControl(Layer):
    """Apply profiles after Base has associated all nodes with their networks."""

    def __init__(self, backend: str = "tc"):
        super().__init__()
        if backend != "tc":
            raise ValueError(f"Unsupported TrafficControl backend: {backend!r}")
        self.__backend = backend
        self.addDependency("Base", False, False)

    def getName(self) -> str:
        return "TrafficControl"

    def getBackend(self) -> str:
        return self.__backend

    def print(self, indent: int = 0) -> str:
        return " " * indent + f"TrafficControl ({self.__backend})\n"

    @staticmethod
    def _networks(emulator: Emulator):
        for (_, kind, _), obj in emulator.getRegistry().getAll().items():
            if kind == "net" and obj.getProfile() is not None:
                yield obj

    def configure(self, emulator: Emulator):
        super().configure(emulator)
        index = 0
        for network in self._networks(emulator):
            network.getProfile().calculate(network)
            # Host HTB identifies each port by its assigned MAC. Single-mode
            # fiber also uses the next-hop MAC to classify routed packets.
            for _, interface in network.getEndpoints():
                index += 1
                interface._setTrafficControlMac("02:5e:" + index.to_bytes(4, "big").hex(":"))

    def render(self, emulator: Emulator):
        if self.__backend == "tc":
            self._renderTc(emulator)

    def _renderTc(self, emulator: Emulator):
        # Base owns the first five fields. Group extensions by node so we only
        # rewrite its file once, preserving legacy and service network rows.
        extensions = defaultdict(dict)
        for network in self._networks(emulator):
            key = (network.getName(), str(network.getPrefix()))
            endpoints = network.getEndpoints()
            per_peer = network.getProfile().requiresPeerCalculation()
            for node, interface in endpoints:
                # The presence of field six selects NetEm even when jitter is zero.
                suffix = str(interface.getJitter() or 0)
                # A lone port on a per-peer network has an explicit empty array.
                if per_peer or interface.hasPeerProperties():
                    suffix += ":" + self._serializePeers(interface, endpoints)
                extensions[node][key] = suffix

        for node, by_network in extensions.items():
            ifinfo = node.getFile("/ifinfo.txt")
            rows = []
            for row in ifinfo.get()[1].splitlines():
                fields = row.split(":", 5)
                suffix = by_network.get(tuple(fields[:2]))
                if suffix is not None:
                    row = ":".join([*fields[:5], suffix])
                rows.append(row)
            ifinfo.setContent("\n".join(rows) + "\n")

    @staticmethod
    def _serializePeers(interface: Interface, endpoints: list[tuple[Node, Interface]]) -> str:
        """Group delay and jitter in ms and loss in percent by next-hop MAC."""
        return json.dumps([
            {
                "mac": peer.getTrafficControlMac(),
                "latency": interface.getLatency(peer),
                "jitter": interface.getJitter(peer),
                "drop": interface.getPacketDrop(peer),
            }
            for _, peer in endpoints if peer is not interface
        ], separators=(",", ":"), allow_nan=False)

    def writeHostFiles(self, emulator: Emulator, getContainerName: Callable[[Node], str],
                       getNetworkName: Callable[[Network], str]) -> None:
        """Write shared HTB configuration in the local Docker output directory.

        Docker supplies its naming functions so the host script uses exactly
        the container and network names that appear in docker-compose.yml.
        """
        networks = []
        for network in self._networks(emulator):
            name = getNetworkName(network)
            rate = network._getSharedBandwidth()
            ports = [
                {
                    "container": getContainerName(node),
                    "mac": iface.getTrafficControlMac(),
                    "address": str(iface.getAddress()),
                    "class": f"1:{index * 16:x}",
                }
                for index, (node, iface) in enumerate(network.getEndpoints(), 1)
            ]
            # Include the deployment names in the IFB identity. Linux limits
            # device names to 15 characters, including the "ifb" prefix.
            identity = "\0".join([name, *(port["container"] for port in ports)])
            # Keep the same IFB name when a host changes or disables the rate.
            ifb = "ifb" + sha256(identity.encode()).hexdigest()[:12] if ports else None
            networks.append({
                "network": name,
                "interface": network.getName(),
                "bandwidth_bps": rate,
                "ifb": ifb,
                "ports": ports,
            })
        if not networks:
            return

        directory = Path("traffic_control")
        directory.mkdir(exist_ok=True)
        (directory / "networks.yaml").write_text(
            yaml.safe_dump({"networks": networks}, sort_keys=False), encoding="utf-8")
        script = directory / "host_tc.sh"
        script.write_text(TrafficControlFileTemplates["host_tc_script"], encoding="utf-8")
        script.chmod(0o755)
