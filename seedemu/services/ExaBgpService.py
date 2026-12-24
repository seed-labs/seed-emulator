from __future__ import annotations

from ipaddress import ip_network
from typing import List

from seedemu.core import Node, OptionRegistry, Server, Service
from seedemu.core.enums import NodeRole
from seedemu.layers._bgp_metadata import (
    BGP_COMMUNITY_LOCAL,
    BGP_KIND_IBGP,
    BGP_LOCAL_PREF,
    get_bgp_sessions,
    render_frr_community,
)


EXABGP_CONFIG = """\
process manual-control {{
  run /bin/sh /etc/exabgp/manual-control.sh;
  encoder text;
}}

{neighbors}
"""

EXABGP_NEIGHBOR = """\
neighbor {peer_address} {{
  router-id {local_address};
  local-address {local_address};
  local-as {local_asn};
  peer-as {peer_asn};
  hold-time {hold_time};
  family {{
    ipv4 unicast;
  }}
  api {{
    processes [ manual-control ];
  }}
{static_block}}}
"""

# Keep the FIFO open between one-off announce and withdraw commands.
EXABGP_MANUAL_CONTROL = """\
set -e
mkdir -p /run/exabgp
fifo=/run/exabgp/manual.in
test -p "$fifo" || mkfifo "$fifo"
exec 3<>"$fifo"
exec cat <&3
"""


# Run explicitly with "sh /etc/exabgp/start.sh" once the peer addresses are reachable.
EXABGP_START = """\
set -eu
log=/var/log/exabgp/exabgp.log
if ! pgrep -x exabgp >/dev/null; then
    mkdir -p /var/log/exabgp
    nohup env exabgp.daemon.drop=false exabgp.daemon.user=root exabgp.api.ack=false \\
        exabgp /etc/exabgp/exabgp.conf </dev/null >>"$log" 2>&1 &
fi

# Wait for the control process so the next command can use the FIFO.
for attempt in $(seq 1 10); do
    if pgrep -x exabgp >/dev/null && [ -p /run/exabgp/manual.in ]; then
        exit 0
    fi
    sleep 1
done
echo "ExaBGP did not become ready. Check $log" >&2
exit 1
"""


class ExaBgpServer(Server):
    """Originate IPv4 routes on the bound Host's explicit BGP sessions."""

    def __init__(self):
        super().__init__()
        self.__announce_prefixes: List[str] = []
        self.setDisplayName("ExaBGP Control Plane Speaker")

    def addAnnouncement(self, prefix: str) -> ExaBgpServer:
        """Announce a static IPv4 prefix to all configured neighbors."""
        network = ip_network(prefix, strict=False)
        if network.version != 4:
            raise ValueError("ExaBGP supports IPv4 announcements only")
        if str(network) not in self.__announce_prefixes:
            self.__announce_prefixes.append(str(network))
        return self

    def _renderNeighbor(self, session: dict) -> str:
        attributes = ""
        if session["kind"] == BGP_KIND_IBGP:
            # Tag internal origins like the Router backends' local routes.
            community = render_frr_community(session["local_asn"], BGP_COMMUNITY_LOCAL)
            attributes = f" large-community [ {community} ] local-preference {BGP_LOCAL_PREF}"
        routes = "".join(
            f"    route {prefix} next-hop self{attributes};\n"
            for prefix in self.__announce_prefixes
        )
        static_block = "  static {\n" + routes + "  }\n" if routes else ""
        return EXABGP_NEIGHBOR.format(static_block=static_block, **session)

    def install(self, node: Node):
        """Install the speaker and its manual launcher without opening BGP sessions."""
        sessions = get_bgp_sessions(node)
        neighbors = "\n".join(self._renderNeighbor(session) for session in sessions)
        # A speaker originates routes but should not forward packets to its gateway.
        node.setOption(OptionRegistry().sysctl_netipv4_ip_forward(False))
        node.addSoftware("exabgp")
        node.setFile("/etc/exabgp/exabgp.conf", EXABGP_CONFIG.format(neighbors=neighbors))
        node.setFile("/etc/exabgp/manual-control.sh", EXABGP_MANUAL_CONTROL)
        node.setFile("/etc/exabgp/start.sh", EXABGP_START)


class ExaBgpService(Service):
    """Install ExaBGP on a Host after Ebgp and Ibgp have recorded the sessions."""

    def __init__(self):
        super().__init__()
        self.addDependency("Routing", False, False)
        self.addDependency("Ebgp", False, True)
        self.addDependency("Ibgp", False, True)

    def _createServer(self) -> ExaBgpServer:
        return ExaBgpServer()

    def _doConfigure(self, node: Node, server: ExaBgpServer):
        label = f"AS{node.getAsn()}/{node.getName()}"
        if node.getRole() != NodeRole.Host or not node.isBgpSpeaker:
            raise ValueError(
                f"ExaBgpService on {label} requires a Host with enableBgpSpeaker()"
            )
        if any(target is node for _, target in self.getTargets()):
            raise ValueError(f"Only one ExaBgpService instance can be bound to Host {label}")

        sessions = get_bgp_sessions(node)
        if not sessions:
            raise ValueError(f"ExaBGP on {label} requires at least one eBGP or iBGP neighbor")
        for session in sessions:
            if not 3 <= session["hold_time"] <= 65535:
                raise ValueError(f"ExaBGP on {label} requires a hold time of 3 to 65535 seconds")

    def getName(self) -> str:
        return "ExaBgpService"

    def print(self, indent: int) -> str:
        return " " * indent + "ExaBgpServiceLayer\n"
