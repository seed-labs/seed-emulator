from __future__ import annotations
from collections import deque
from seedemu.core.enums import NetworkType, NodeRole
from .Base import Base
from seedemu.core import ScopedRegistry, Node, Router, Graphable, Emulator, Layer
from typing import Dict, List, Optional, Set, Tuple
from ._bgp_metadata import (
    BGP_KIND_IBGP,
    DEFAULT_BGP_HOLD_TIME,
    DEFAULT_BGP_KEEPALIVE_TIME,
    get_ospf_interface_intents,
    install_router_bgp_session,
    normalize_bgp_timers,
)

IBGP_MODE_FULL_MESH = "full-mesh"
IBGP_MODE_ROUTE_REFLECTOR = "route-reflector"
IBGP_MODE_DISABLED = "disabled"

IBGP_MODES = {
    IBGP_MODE_FULL_MESH,
    IBGP_MODE_ROUTE_REFLECTOR,
    IBGP_MODE_DISABLED,
}


class Ibgp(Layer, Graphable):
    """!
    @brief The Ibgp (iBGP) layer.

    This layer automatically sets up full-mesh iBGP or Route Reflector based
    iBGP sessions between routers within each AS. BGP-only speakers use
    explicit sessions configured with addBgpSpeakerPeering().
    """
    __masked: Set[int]
    __hold_time: int
    __keepalive_time: int
    __bgp_speaker_peerings: Tuple[Tuple[Router, Router], ...] = ()

    def __init__(self):
        """!
        @brief Ibgp (iBGP) layer constructor.
        """
        super().__init__()
        self.__masked = set()
        self.__hold_time = DEFAULT_BGP_HOLD_TIME
        self.__keepalive_time = DEFAULT_BGP_KEEPALIVE_TIME
        self.addDependency('Ospf', False, False)

    def __dfs(self, start: Node, visited: List[Node], netname: str = 'self'):
        """!
        @brief do a DFS and find all local routers to setup IBGP.

        @param start node to start from.
        @param visited list to store nodes.
        @param netname name of the net - for log only.
        """
        if start in visited:
            return
        
        self._log('found node: as{}/{} via {}'.format(start.getAsn(), start.getName(), netname))
        visited.append(start)

        for iface in start.getInterfaces():
            net = iface.getNet()

            if net.getType() != NetworkType.Local:
                continue

            neighs: List[Node] = net.getAssociations()

            for neigh in neighs:
                role = neigh.getRole()
                if role != NodeRole.Router and role != NodeRole.BorderRouter and role != NodeRole.OpenVpnRouter: 
                    continue
                # A speaker cannot forward traffic between two parts of the ordinary mesh.
                if neigh.isBgpSpeakerOnly():
                    continue
                
                self.__dfs(neigh, visited, net.getName())


    def getName(self) -> str:
        return 'Ibgp'

    @staticmethod
    def _validateBgpSpeakerPair(r1: Router, r2: Router) -> None:
        if not isinstance(r1, Router) or not isinstance(r2, Router):
            raise TypeError("addBgpSpeakerPeering expects two Router objects")
        if r1 is r2:
            raise ValueError("A BGP speaker cannot peer with itself")
        if not r1.isBgpSpeakerOnly():
            raise ValueError("The first router must use a BGP speaker-only backend")
        if r1.getAsn() != r2.getAsn() or r2.getRole() == NodeRole.RouteServer:
            raise ValueError("iBGP peers must be routers in the same AS")

    def addBgpSpeakerPeering(self, r1: Router, r2: Router) -> Ibgp:
        """Peer BGP-only speaker r1 with r2 in the same AS, independently of the automatic mesh.

        Use shared LAN addresses when possible. For a remote router the AS
        must provide internal routing to its loopback and back to the speaker LAN.
        """
        self._validateBgpSpeakerPair(r1, r2)
        if (r1, r2) not in self.__bgp_speaker_peerings and (r2, r1) not in self.__bgp_speaker_peerings:
            self.__bgp_speaker_peerings += ((r1, r2),)
        return self

    def getBgpSpeakerPeerings(self) -> List[Tuple[Router, Router]]:
        """Return a copy of all declared speaker peerings, including disabled pairs."""
        return list(self.__bgp_speaker_peerings)

    def _getActiveBgpSpeakerPeerings(self, asn: int) -> List[Tuple[Router, Router]]:
        """Select this AS's declared pairs for which both endpoints have iBGP enabled."""
        return [(speaker, peer) for speaker, peer in self.__bgp_speaker_peerings
                if speaker.getAsn() == asn and not self.__is_ibgp_disabled(speaker)
                and not self.__is_ibgp_disabled(peer)]

    @staticmethod
    def _resolveBgpSpeakerEndpoints(speaker: Router, peer: Router):
        """Find the first and last LAN hops along a shortest in-AS router path."""
        queue = deque([(speaker, None, None)])
        visited = {speaker}
        while queue:
            node, source, gateway = queue.popleft()
            for iface in node.getInterfaces():
                net = iface.getNet()
                if net.getType() != NetworkType.Local:
                    continue
                for other in net.getRouters():
                    if other in visited or other.getAsn() != speaker.getAsn():
                        continue
                    remote = next(i for i in other.getInterfaces() if i.getNet() is net)
                    if other is peer:
                        if node is speaker:
                            return iface.getAddress(), remote.getAddress(), None, None
                        # A second speaker also needs a host route back to the first one.
                        if peer.isBgpSpeakerOnly():
                            return source, remote.getAddress(), gateway, iface.getAddress()
                        return source, peer.getLoopbackAddress(), gateway, None
                    visited.add(other)
                    # Only forwarding routers can serve as intermediate hops.
                    if not other.isBgpSpeakerOnly():
                        queue.append((other, source or iface.getAddress(), gateway or remote.getAddress()))
        raise ValueError("AS{} has no internal path from {} to {}".format(
            speaker.getAsn(), speaker.getName(), peer.getName()))

    def _configureBgpSpeakerPair(self, speaker: Router, peer: Router, igp_table: str):
        src, dst, via, reverse_via = self._resolveBgpSpeakerEndpoints(speaker, peer)
        peer_table = igp_table
        # Only the forwarding peer needs to resolve the speaker's next hop.
        if via is None and igp_table == "t_ospf" and not peer.isBgpSpeakerOnly():
            lan = next(i.getNet() for i in peer.getInterfaces() if i.getAddress() == dst)
            ospf = get_ospf_interface_intents(peer)
            # A masked LAN is absent from OSPF, while a passive LAN is still advertised.
            if lan.isDirect() and lan.getName() not in ospf["active"] + ospf["passive"]:
                peer_table = "t_direct"

        for local, remote, address, neighbor, gateway in (
            (speaker, peer, src, dst, via), (peer, speaker, dst, src, reverse_via)
        ):
            reflector = local.isRouteReflector()
            install_router_bgp_session(local, {
                "name": "ibgp_{}".format(remote.getName()),
                "kind": BGP_KIND_IBGP,
                "local_asn": local.getAsn(),
                "peer_asn": remote.getAsn(),
                "local_address": str(address),
                "peer_address": str(neighbor),
                "peer_gateway": str(gateway) if gateway else None,
                "igp_table": peer_table if local is peer else igp_table,
                "passive": local is peer,
                "route_reflector_client": reflector,
                "route_reflector_cluster_id": local.getBgpClusterId() if reflector else None,
                "hold_time": self.__hold_time,
                "keepalive_time": self.__keepalive_time,
            })

    def setTimers(
        self,
        holdTime: Optional[int] = None,
        keepaliveTime: Optional[int] = None,
    ) -> Ibgp:
        """!
        @brief Set default iBGP hold and keepalive timers.

        @param holdTime BGP hold time, in seconds.
        @param keepaliveTime BGP keepalive time, in seconds.

        @returns self, for chaining API calls.
        """
        timers = normalize_bgp_timers(
            self.__hold_time if holdTime is None else holdTime,
            self.__keepalive_time if keepaliveTime is None else keepaliveTime,
        )
        self.__hold_time = timers["hold_time"]
        self.__keepalive_time = timers["keepalive_time"]
        return self

    def getTimers(self) -> Dict[str, int]:
        """!
        @brief Get iBGP timer defaults used by this layer.

        @returns dict with hold_time and keepalive_time.
        """
        return {
            "hold_time": self.__hold_time,
            "keepalive_time": self.__keepalive_time,
        }

    def maskAsn(self, asn: int) -> Ibgp:
        """!
        @brief Mask an AS.

        By default, Ibgp layer will add iBGP peering for all ASes. Use this
        method to mask an AS and disable iBGP.

        @param asn AS to mask.

        @returns self, for chaining API calls.
        """
        self.__masked.add(asn)

        return self
    
    def getMaskedAsns(self) -> Set[int]:
        """!
        @brief Get set of masked ASNs.
        
        @return set of ASNs.
        """
        return self.__masked

    def __is_ibgp_disabled(self, router: Node) -> bool:
        return hasattr(router, "isControlPlaneDisabled") and router.isControlPlaneDisabled("ibgp")

    def __get_igp_table(self, emulator: Emulator, asn: int) -> str:
        reg = emulator.getRegistry()
        # Without OSPF, BIRD has no t_ospf table. Resolve recursive next hops through master4.
        if not reg.has('seedemu', 'layer', 'Ospf') or asn in reg.get('seedemu', 'layer', 'Ospf').getMaskedAsns():
            return "master4"
        if reg.has('seedemu', 'layer', 'Mpls'):
            mpls = reg.get('seedemu', 'layer', 'Mpls')
            if hasattr(mpls, "getEnabled") and asn in mpls.getEnabled():
                return "master4"
        return "t_ospf"

    def configure(self, emulator: Emulator):
        reg = emulator.getRegistry()
        base: Base = reg.get('seedemu', 'layer', 'Base')
        for asn in base.getAsns():
            asobj = base.getAutonomousSystem(asn)
            if int(asn) in self.__masked:
                asobj.setIbgpMode(IBGP_MODE_DISABLED)

            asobj.completeIbgpSetup()
            mode = asobj.getIbgpMode()
            if mode == IBGP_MODE_DISABLED: continue

            self._log('setting up IBGP peering for as{}...'.format(asn))
            routers: List[Node] = ScopedRegistry(str(asn), reg).getByType('rnode')
            routers_map: Dict[str, Node] = {router.getName(): router for router in routers}
            participant_names = asobj.getIbgpParticipants()
            disabled = {name for name, router in routers_map.items() if self.__is_ibgp_disabled(router)}
            active_names = participant_names - disabled
            active_routers_map = {
                name: router for name, router in routers_map.items()
                if name in active_names
            }
            igp_table = self.__get_igp_table(emulator, asn)

            for speaker, peer in self._getActiveBgpSpeakerPeerings(asn):
                self._validateBgpSpeakerPair(speaker, peer)
                for endpoint in (speaker, peer):
                    if routers_map.get(endpoint.getName()) is not endpoint:
                        raise ValueError("Unregistered iBGP endpoint AS{}/{}".format(asn, endpoint.getName()))
                self._configureBgpSpeakerPair(speaker, peer, igp_table)

            if mode == IBGP_MODE_ROUTE_REFLECTOR:
                clusters = asobj._aggregateBgpClusters()
                self._render_rr_mode(asn, clusters, active_routers_map, igp_table)
                continue

            self._render_full_mesh_mode(
                asn,
                [active_routers_map[name] for name in sorted(active_routers_map.keys())],
                igp_table,
            )

    def _render_rr_mode(self, asn: int, clusters: Dict[str, Tuple[Set[str], Set[str]]], routers_map: Dict[str, Node], igp_table: str = "t_ospf"):
        """!
        @brief Render Route Reflector based iBGP sessions for one AS.

        @param asn AS number being rendered.
        @param clusters mapping from cluster ID to RR names and client names.
        @param routers_map mapping from router name to router node.
        """
        self._log('setting up IBGP (Route Reflector) for as{}...'.format(asn))

        all_rr_names: Set[str] = set()

        for cluster_id, (rr_names, client_names) in clusters.items():
            all_rr_names.update(rr_names)

            for rr_name in sorted(rr_names):
                if rr_name not in routers_map:
                    continue

                rr_node = routers_map[rr_name]
                rr_address = rr_node.getLoopbackAddress()

                for client_name in sorted(client_names):
                    if client_name not in routers_map:
                        continue

                    client_node = routers_map[client_name]
                    client_address = client_node.getLoopbackAddress()
                    install_router_bgp_session(
                        rr_node,
                        {
                            "name": "Ibgp_rr_client_{}".format(client_name),
                            "kind": "ibgp",
                            "local_address": str(rr_address),
                            "local_asn": asn,
                            "peer_address": str(client_address),
                            "peer_asn": asn,
                            "export_policy": "all",
                            "next_hop_self": False,
                            "igp_table": igp_table,
                            "passive": True,
                            "route_reflector_client": True,
                            "route_reflector_cluster_id": cluster_id,
                            "hold_time": self.__hold_time,
                            "keepalive_time": self.__keepalive_time,
                        },
                    )
                    install_router_bgp_session(
                        client_node,
                        {
                            "name": "Ibgp_rr_{}".format(rr_name),
                            "kind": "ibgp",
                            "local_address": str(client_address),
                            "local_asn": asn,
                            "peer_address": str(rr_address),
                            "peer_asn": asn,
                            "export_policy": "all",
                            "next_hop_self": True,
                            "igp_table": igp_table,
                            "hold_time": self.__hold_time,
                            "keepalive_time": self.__keepalive_time,
                        },
                    )

                    self._log(
                        'adding RR peering: {}(RR) <-> {}(client) cluster {} (as{})'.format(
                            rr_name, client_name, cluster_id, asn
                        )
                    )

        sorted_rrs = sorted(
            [routers_map[name] for name in all_rr_names if name in routers_map],
            key = lambda router: router.getName()
        )

        for i in range(len(sorted_rrs)):
            for j in range(i + 1, len(sorted_rrs)):
                node_a = sorted_rrs[i]
                node_b = sorted_rrs[j]

                install_router_bgp_session(
                    node_a,
                    {
                        "name": "Ibgp_rr_mesh_{}".format(node_b.getName()),
                        "kind": "ibgp",
                        "local_address": str(node_a.getLoopbackAddress()),
                        "local_asn": asn,
                        "peer_address": str(node_b.getLoopbackAddress()),
                        "peer_asn": asn,
                        "export_policy": "all",
                        "next_hop_self": False,
                        "igp_table": igp_table,
                        "hold_time": self.__hold_time,
                        "keepalive_time": self.__keepalive_time,
                    },
                )
                install_router_bgp_session(
                    node_b,
                    {
                        "name": "Ibgp_rr_mesh_{}".format(node_a.getName()),
                        "kind": "ibgp",
                        "local_address": str(node_b.getLoopbackAddress()),
                        "local_asn": asn,
                        "peer_address": str(node_a.getLoopbackAddress()),
                        "peer_asn": asn,
                        "export_policy": "all",
                        "next_hop_self": False,
                        "igp_table": igp_table,
                        "hold_time": self.__hold_time,
                        "keepalive_time": self.__keepalive_time,
                    },
                )

                self._log(
                    'adding RR mesh peering: {} <-> {} (as{})'.format(
                        node_a.getName(), node_b.getName(), asn
                    )
                )

    def _render_full_mesh_mode(self, asn: int, routers: List[Node], igp_table: str = "t_ospf"):
        """!
        @brief Render the legacy full-mesh iBGP sessions for one AS.

        @param asn AS number being rendered.
        @param routers routers participating in the legacy iBGP mesh.
        """
        self._log('setting up IBGP (Full Mesh) for as{}...'.format(asn))
        allowed_names = {router.getName() for router in routers}

        for local in routers:
            self._log('setting up IBGP peering on as{}/{}...'.format(asn, local.getName()))

            remotes = []
            self.__dfs(local, remotes)

            n = 1
            for remote in remotes:
                if local == remote:
                    continue
                if remote.getName() not in allowed_names:
                    continue

                laddr = local.getLoopbackAddress()
                raddr = remote.getLoopbackAddress()
                install_router_bgp_session(
                    local,
                    {
                        "name": "ibgp{}".format(n),
                        "kind": "ibgp",
                        "local_address": str(laddr),
                        "local_asn": asn,
                        "peer_address": str(raddr),
                        "peer_asn": asn,
                        "export_policy": "all",
                        "next_hop_self": False,
                        "igp_table": igp_table,
                        "hold_time": self.__hold_time,
                        "keepalive_time": self.__keepalive_time,
                    },
                )

                n += 1

                self._log('adding peering: {} <-> {} (ibgp, as{})'.format(laddr, raddr, asn))

    def render(self, emulator: Emulator):
        pass

    def _doCreateGraphs(self, emulator: Emulator):
        base: Base = emulator.getRegistry().get('seedemu', 'layer', 'Base')
        for asn in base.getAsns():
            asobj = base.getAutonomousSystem(asn)
            if int(asn) in self.__masked:
                asobj.setIbgpMode(IBGP_MODE_DISABLED)
            asobj.completeIbgpSetup()
            mode = asobj.getIbgpMode()
            if mode == IBGP_MODE_DISABLED: continue
            asobj.createGraphs(emulator)
            l2graph = asobj.getGraph('AS{}: Layer 2 Connections'.format(asn))
            ibgpgraph = self._addGraph('AS{}: iBGP sessions'.format(asn), False)
            ibgpgraph.copy(l2graph)
            for edge in ibgpgraph.edges:
                edge.style = 'dotted'

            scope = ScopedRegistry(str(asn), emulator.getRegistry())
            rtrs = scope.getByType('rnode').copy()
            routers_map: Dict[str, Node] = {router.getName(): router for router in rtrs}
            disabled = {name for name, router in routers_map.items() if self.__is_ibgp_disabled(router)}
            active_names = asobj.getIbgpParticipants() - disabled

            # Draw the same enabled speaker peerings that configure() installs.
            for speaker, peer in self._getActiveBgpSpeakerPeerings(asn):
                ibgpgraph.addEdge('Router: {}'.format(speaker.getName()),
                                  'Router: {}'.format(peer.getName()), style='solid')

            if mode == IBGP_MODE_ROUTE_REFLECTOR:
                clusters = asobj._aggregateBgpClusters()
                all_rrs: Set[str] = set()
                for _cluster_id, (rr_names, client_names) in clusters.items():
                    all_rrs.update(rr_names)
                    for rr_name in rr_names:
                        for client_name in client_names:
                            if rr_name in active_names and client_name in active_names:
                                ibgpgraph.addEdge(
                                    'Router: {}'.format(rr_name),
                                    'Router: {}'.format(client_name),
                                    style = 'solid'
                                )
                rtrs = [
                    routers_map[name]
                    for name in sorted(all_rrs)
                    if name in routers_map and name in active_names
                ]
            else:
                rtrs = [routers_map[name] for name in sorted(active_names) if name in routers_map]

            while len(rtrs) > 0:
                a = rtrs.pop()
                for b in rtrs:
                    ibgpgraph.addEdge('Router: {}'.format(a.getName()), 'Router: {}'.format(b.getName()), style = 'solid')
            

    def print(self, indent: int) -> str:
        out = ' ' * indent
        out += 'IbgpLayer:\n'

        indent += 4
        out += ' ' * indent
        out += 'Masked ASes:\n'

        indent += 4
        for asn in self.__masked:
            out += ' ' * indent
            out += '{}\n'.format(asn)

        return out
