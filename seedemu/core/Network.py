from __future__ import annotations
from ipaddress import IPv4Network, IPv4Address
from .RemoteAccessProvider import RemoteAccessProvider
from .ExternalConnectivityProvider import ExternalConnectivityProvider
from .Printable import Printable
from .NetworkProfile import NetworkProfile
from .enums import NetworkType, NodeRole
from .Registry import Registrable
from .AddressAssignmentConstraint import AddressAssignmentConstraint, Assigner
from .Visualization import Vertex
from typing import TYPE_CHECKING, Dict, Tuple, List, Union

if TYPE_CHECKING:
    from .Node import Interface, Node


class Network(Printable, Registrable, Vertex):
    """!
    @brief The network class.

    This class represents a network.
    """
    __type: NetworkType
    __prefix: IPv4Network
    __name: str
    __scope: str
    __aac: AddressAssignmentConstraint
    __assigners: Dict[NodeRole, Assigner]

    __connected_nodes: List['Node']

    __d_latency: int       # in ms
    __d_bandwidth: int     # in bps
    __d_drop: float        # percentage
    __profile: NetworkProfile | None = None
    __sharedBandwidth: int | None = None
    __label: dict[str, str] | None = None

    __mtu: int

    __direct: bool

    # these two should be aggregated into a single instance of a common base class ?!
    __rap: RemoteAccessProvider
    __ecp: ExternalConnectivityProvider

    def __init__(self, name: str, type: NetworkType, prefix: IPv4Network, aac: AddressAssignmentConstraint = None, direct: bool = False):
        """!
        @brief Network constructor.

        @param name name of the network. Note that this is considered a "local"
        name. Networks can have the same name, as long as they are in different
        contexts (i.e., different AS).
        @param type type of the network.
        @param prefix prefix of the network.
        @param aac (optional) AddressAssignmentConstraint to use.
        @param direct (optional) mark network as direct. A direct network will be
        loaded to RIB by routing layer. Default to False.
        """
        super().__init__()

        self.__name = name
        self.__type = type
        self.__prefix = prefix
        self.__aac = aac if aac != None else AddressAssignmentConstraint()
        self.__assigners = {}

        self.__connected_nodes = []

        ahost =  self.__aac.getOffsetAssigner(NodeRole.Host)
        arouter = self.__aac.getOffsetAssigner(NodeRole.Router)
        self.__assigners[ NodeRole.BorderRouter ] = arouter
        self.__assigners[ NodeRole.Router ] = arouter
        self.__assigners[ NodeRole.OpenVpnRouter ] = arouter
        self.__assigners[ NodeRole.Host ] = ahost
        self.__assigners[ NodeRole.ControlService ] = ahost

        self.__d_latency = 0
        self.__d_bandwidth = 0
        self.__d_drop = 0

        self.__mtu = 1500

        self.__direct = direct

        self.__rap = None
        self.__ecp = None

    def isDirect(self) -> bool:
        """!
        @brief test if this network is direct network. A direct network will be
        added to RIB of routing daemons.

        @returns true if direct, false otherwise.
        """

        return self.__direct

    def setDirect(self, direct: bool) -> Network:
        """!
        @brief set if this network is direct network. A direct network will be
        added to RIB of routing daemons.

        @param direct bool, true to set the network as direct, false otherwise.

        @returns self, for chaining API calls.
        """

        self.__direct = direct

        return self

    def setMtu(self, mtu: int) -> Network:
        """!
        @brief Set MTU of this network.

        @param mtu MTU.

        @returns self, for chaining API calls.
        """
        self.__mtu = mtu

        return self

    def getMtu(self) -> int:
        """!
        @brief Get MTU of this network.

        @returns mtu.
        """
        return self.__mtu

    def setProfile(self, profile: NetworkProfile | None) -> Network:
        """Select a medium model. Only the TrafficControl layer activates it."""
        if profile is not None and not isinstance(profile, NetworkProfile):
            raise TypeError("profile must be a NetworkProfile or None")
        self.__profile = profile
        self.__sharedBandwidth = None
        return self

    def getProfile(self) -> NetworkProfile | None:
        return self.__profile

    def _setSharedBandwidth(self, bandwidth: int) -> Network:
        """Set the aggregate capacity in bit/s. Zero disables rate limiting."""
        if type(bandwidth) is not int or bandwidth < 0:
            raise ValueError("shared bandwidth must be a non-negative integer")
        self.__sharedBandwidth = bandwidth
        return self

    def _getSharedBandwidth(self) -> int | None:
        """Return the calculated rate, or None before the profile is applied."""
        return self.__sharedBandwidth

    def getEndpoints(self) -> list[tuple[Node, Interface]]:
        """Return the (node, interface) pairs belonging to this exact network."""
        return [(node, iface) for node in dict.fromkeys(self.getAssociations())
                for iface in node.getInterfaces() if iface.getNet() is self]

    def setLabel(self, key: str, value: str) -> Network:
        """Set a network label for the compiler to export as metadata."""
        self.getLabel()[key] = value
        return self

    def getLabel(self) -> dict[str, str]:
        """Return this network's label dictionary, creating it on first use."""
        if self.__label is None:
            self.__label = {}
        return self.__label

    def setDefaultLinkProperties(self, latency: int = 0, bandwidth: int = 0, packetDrop: float = 0) -> Network:
        """!
        @brief Set default link properties of interfaces attached to the network.

        @param latency (optional) latency to add to the link in ms, default 0. Note that this will be
        apply on all interfaces, meaning the rtt between two hosts will be 2 * latency.
        @param bandwidth (optional) egress bandwidth of the link in bps, 0 for unlimited, default 0.
        @param packetDrop (optional) link packet drop as percentage, 0 for unlimited, default 0.

        @returns self, for chaining API calls.
        """
        assert latency >= 0, 'invalid latency'
        assert bandwidth >= 0, 'invalid bandwidth'
        assert packetDrop >= 0 and packetDrop <= 100, 'invalid packet drop'

        self.__d_latency = latency
        self.__d_bandwidth = bandwidth
        self.__d_drop = packetDrop

        return self

    def setType(self, newType: NetworkType) -> Network:
        """!
        @brief overrides network type of this network. Do not use this unless
        you know what you are doing.

        @param newType new net type.

        @returns self, for chaining API calls.
        """
        self.__type = newType

        return self

    def getDefaultLinkProperties(self) -> Tuple[int, int, float]:
        """!
        @brief Get default link properties.

        @returns tuple (latency, bandwidth, packet drop)
        """
        return (self.__d_latency, self.__d_bandwidth, self.__d_drop)

    def getName(self) -> str:
        """!
        @brief Get name of this network.

        @returns name.
        """
        return self.__name

    def getFullName(self) -> str:
        """!
        @brief Get the scoped network name used in Compose configurations.

        For example, AS150's net0 is net_150_net0 and IX100's ix100 is
        net_ix_ix100. Bridge networks retain their local name. This does
        not include the project prefix added by Docker Compose.

        @returns scoped network name.
        @raises RuntimeError if a non-bridge network has not been registered.
        """
        if self.__type == NetworkType.Bridge:
            return self.__name
        scope = getattr(self, '_rscope', None)
        if scope is None or scope == 'undefined':
            raise RuntimeError("Network must be registered before getting its full name")
        return 'net_{}_{}'.format(scope, self.__name)

    def getType(self) -> NetworkType:
        """!
        @brief Get type of this network.

        @returns type.
        """
        return self.__type

    def getPrefix(self) -> IPv4Network:
        """!
        @brief Get prefix of this network.

        @returns prefix.
        """
        return self.__prefix

    def setHostIpRange(self, hostStart:int , hostEnd: int, hostStep: int):
        """!
        @brief Set IP Range for host nodes

        @param hostStart start address offset of host nodes.
        @param hostEnd end address offset of host nodes.
        @param hostStep end step of host address.
        """

        self.__aac.setHostIpRange(hostStart, hostEnd, hostStep)
        self.__assigners[NodeRole.Host] = self.__aac.getOffsetAssigner(NodeRole.Host)

        return self

    def setDhcpIpRange(self, dhcpStart:int, dhcpEnd: int):
        """!
        @brief Set IP Range for DHCP Server to use

        @param dhcpStart start address offset of dhcp clients.
        @param dhcpEnd end address offset of dhcp clients.
        """
        self.__aac.setDhcpIpRange(dhcpStart, dhcpEnd)
        return self


    def setRouterIpRange(self, routerStart:int, routerEnd:int, routerStep: int):

        """!
        @brief Set IP Range for router nodes

        @param routerStart start address offset of router nodes.
        @param routerEnd end address offset of router nodes.
        @param routerStep end step of router address.
        """

        self.__aac.setRouterIpRange(routerStart, routerEnd, routerStep)
        self.__assigners[NodeRole.Router] = self.__aac.getOffsetAssigner(NodeRole.Router)
        self.__assigners[NodeRole.OpenVpnRouter] = self.__aac.getOffsetAssigner(NodeRole.OpenVpnRouter)
        return self

    def getDhcpIpRange(self) -> list:
        """!
        @brief Get IP range for DHCP server to use.
        """
        return self.__aac.getDhcpIpRange()

    def assign(self, nodeRole: NodeRole, asn: int = -1) -> IPv4Address:
        """!
        @brief Assign IP for interface.

        @param nodeRole role of the node getting this assignment.
        @param asn optional. If interface type is InternetExchange, the asn for
        IP address mapping.
        """
        assert not (nodeRole == nodeRole.Host and self.__type == NetworkType.InternetExchange), 'trying to assign IX network to non-router node'

        if self.__type == NetworkType.InternetExchange: return self.__prefix[self.__aac.mapIxAddress(asn)]
        return self.__prefix[self.__assigners[nodeRole].next()]

    def associate(self, node: 'Node'):
        """!
        @brief Associate the node with network.

        @param node node.
        """
        self.__connected_nodes.append(node)

    def getAssociations(self) -> List['Node']:
        """!
        @brief Get list of associated nodes.

        @returns list of nodes.
        """
        return self.__connected_nodes

    def getRouters(self) -> List['Node']:
        """!
        @brief Get router objects attached to this network.

        Includes ordinary, border and OpenVPN routers, but not route servers.
        Call after nodes have been configured, normally after emulator.render().

        @returns a new list of router objects, without duplicates.
        """
        roles = (NodeRole.Router, NodeRole.BorderRouter, NodeRole.OpenVpnRouter)
        routers = []
        for node in self.__connected_nodes:
            if node.getRole() in roles and node not in routers:
                routers.append(node)
        return routers

    def isValidRouter(self, ip_address: Union[str, IPv4Address]) -> bool:
        """!
        @brief Check whether an address belongs to a router interface on this network.

        Uses configured interfaces, normally available after emulator.render().
        This checks the emulated configuration, not runtime reachability.

        @param ip_address IPv4 address to check.
        @returns true if a router has this address on this network; false for
            invalid addresses or addresses on other networks.
        """
        try:
            address = IPv4Address(ip_address)
        except (ValueError, TypeError):
            return False
        if address not in self.__prefix:
            return False
        return any(
            interface.getNet() is self and interface.getAddress() == address
            for router in self.getRouters()
            for interface in router.getInterfaces()
        )

    def isIpAddressAvailable(self, ip_address: Union[str, IPv4Address]) -> bool:
        """!
        @brief Check whether an IPv4 host address is unused on this network.

        Uses configured interfaces, normally available after emulator.render().
        Invalid, out-of-subnet and occupied addresses return false. Network and
        broadcast addresses are excluded for subnets shorter than /31.
        The query does not reserve an address or inspect runtime DHCP leases,
        compiler-selected gateways, or pending network attachments.

        @param ip_address IPv4 address to check.
        @returns true if this is a usable address with no configured occupant.
        """
        try:
            address = IPv4Address(ip_address)
        except (ValueError, TypeError):
            return False
        if address not in self.__prefix:
            return False
        if self.__prefix.prefixlen < 31 and address in (
            self.__prefix.network_address, self.__prefix.broadcast_address
        ):
            return False
        return not any(
            interface.getNet() is self and interface.getAddress() == address
            for node in self.__connected_nodes
            for interface in node.getInterfaces()
        )

    def enableRemoteAccess(self, provider: RemoteAccessProvider) -> Network:
        """!
        @brief enable remote access on this network.
                (from outside into the simulation)
        @param provider remote access provider to use.

        @returns self, for chaining API calls.
        """
        assert self.__type == NetworkType.Local, 'remote access can only be enabled on local networks.'
        self.__rap = provider

        return self

    def enableExternalConnectivity(self, provider: ExternalConnectivityProvider) -> Network:
        """
        @brief enable nodes on this emulated network to connect to the 'real' Internet
                (from inside the simulation to the outside)
        """
        assert self.__type == NetworkType.Local, 'external connectivity can only be enabled on local networks.'
        self.__ecp = provider

        return self

    def disableRemoteAccess(self) -> Network:
        """!
        @brief disable remote access on this network.

        @returns self, for chaining API calls.
        """
        self.__rap = None

        return self

    def getRemoteAccessProvider(self) -> RemoteAccessProvider:
        """!
        @brief get the remote access provider for this network.

        @returns RAP, or None.
        """
        return self.__rap

    def getExternalConnectivityProvider(self) -> ExternalConnectivityProvider:
        return self.__ecp

    def getExternalConnectivityProvider(self) -> ExternalConnectivityProvider:
        return self.__ecp

    def getDefaultRouter(self) -> IPv4Address:
        """!
        @brief Get default router for this network.

        @returns default router.
        """
        for __node in self.getAssociations():
            if __node.getRole() == NodeRole.BorderRouter:
                for __interface in __node.getInterfaces():
                    if __interface.getNet() == self:
                        return __interface.getAddress()

        for __node in self.getAssociations():
            if __node.getRole() == NodeRole.Router:
                for __interface in __node.getInterfaces():
                    if __interface.getNet() == self:
                        return __interface.getAddress()

        return None

    def hasDHCPService(self) -> bool:
        """!
        @brief Check if this network has DHCP service.

        @returns true if has DHCP service, false otherwise.
        """
        for __node in self.getAssociations():
            __services = __node.getClasses()
            if "DHCPService" in __services:
                return True
        return False


    def print(self, indent: int) -> str:
        out = ' ' * indent
        out += 'Network {} ({}):\n'.format(self.__name, self.__type)

        indent += 4
        out += ' ' * indent
        out += 'Prefix: {}\n'.format(self.__prefix)
        out += self.__aac.print(indent)

        if self.__rap != None:
            indent += 4
            out += ' ' * indent
            out += 'Remote access provider: {}\n'.format(self.__rap.getName())

        return out
