from __future__ import annotations
import random
import string
from math import isfinite
from .Printable import Printable
from .Network import Network
from .enums import NodeRole
from .Scope import *
from .Registry import Registrable
from .Emulator import Emulator
from .Customizable import Customizable
from .Volume import BaseVolume
from .Configurable import Configurable
from .enums import NetworkType
from .Visualization import Vertex
from ipaddress import IPv4Address, IPv4Interface, ip_network
from typing import List, Dict, Set, Tuple, Optional
from string import ascii_letters
from random import choice
from .BaseSystem import BaseSystem
from .SystemProfile import SystemProfile

DEFAULT_SOFTWARE: List[str] = ['zsh', 'curl', 'nano', 'vim-nox', 'mtr-tiny', 'iproute2', 'iputils-ping', 'tcpdump', 'termshark', 'dnsutils', 'jq', 'ipcalc', 'netcat-openbsd']

ROUTER_BGP_ROLE_EDGE = "edge"
ROUTER_BGP_ROLE_CORE = "core"
ROUTER_BGP_ROLES = {ROUTER_BGP_ROLE_EDGE, ROUTER_BGP_ROLE_CORE}

class File(Printable):
    """!
    @brief File class.

    This class represents a file on a node.
    """

    __content: str
    __path: str

    def __init__(self, path: str, content: str = ''):
        """!
        @brief File constructor.

        Put a file onto a node.

        @param path path of the file.
        @param content content of the file.
        """
        self.__path = path
        self.__content = content

    def setPath(self, path: str) -> File:
        """!
        @brief Update file path.

        @param path new path.

        @returns self, for chaining API calls.
        """
        self.__path = path

        return self

    def setContent(self, content: str) -> File:
        """!
        @brief Update file content.

        @param content content.

        @returns self, for chaining API calls.
        """
        self.__content = content

        return self

    def appendContent(self, content: str) -> File:
        """!
        @brief Append to file.

        @param content content.

        @returns self, for chaining API calls.
        """
        self.__content += content

        return self

    def get(self) -> Tuple[str, str]:
        """!
        @brief Get file path and content.

        @returns a tuple where the first element is path and second element is
        content
        """
        return (self.__path, self.__content)

    def print(self, indent: int) -> str:
        out = ' ' * indent
        out += "{}:\n".format(self.__path)
        indent += 4
        for line in self.__content.splitlines():
            out += ' ' * indent
            out += '> '
            out += line
            out += '\n'
        return out

class Interface(Printable):
    """!
    @brief Interface class.

    This class represents a network interface card.
    """

    __network: Network
    __address: IPv4Address

    # The original link tuple remains usable without TrafficControl.
    __latency: float     # ms
    __bandwidth: int     # Legacy per-interface limit in bps
    __drop: float        # percent
    __jitter: float = 0  # ms
    __latency_peer: Dict[Interface, float]
    __jitter_peer: Dict[Interface, float]
    __drop_peer: Dict[Interface, float]
    __trafficControlMac: str | None = None

    def __init__(self, net: Network):
        """!
        @brief Interface constructor.

        @param net network to connect to.
        """
        self.__address = None
        self.__network = net
        self.__latency, self.__bandwidth, self.__drop = net.getDefaultLinkProperties()
        self.__latency_peer = {}
        self.__jitter_peer = {}
        self.__drop_peer = {}

    def setLinkProperties(self, latency: int = 0, bandwidth: int = 0, packetDrop: float = 0) -> Interface:
        """!
        @brief Set link properties.

        @param latency (optional) latency to add to the link in ms, default 0.
        @param bandwidth (optional) egress bandwidth of the link in bps, 0 for unlimited, default 0.
        @param packetDrop (optional) link packet drop as percentage, 0 for unlimited, default 0.

        @returns self, for chaining API calls.
        """

        assert latency >= 0, 'invalid latency'
        assert bandwidth >= 0, 'invalid bandwidth'
        assert packetDrop >= 0 and packetDrop <= 100, 'invalid packet drop'

        self.__latency = latency
        self.__bandwidth = bandwidth
        self.__drop = packetDrop

        return self

    def getLinkProperties(self) -> Tuple[float, int, float]:
        """!
        @brief Get link properties.

        @returns tuple (latency, bandwidth, packet drop)
        """
        return (self.__latency, self.__bandwidth, self.__drop)

    def setUniformProperties(self, latency: float, jitter: float, packetDrop: float) -> Interface:
        """Set interface defaults without changing any per-peer values."""
        if not isfinite(latency) or latency < 0 or not isfinite(jitter) or jitter < 0:
            raise ValueError("latency and jitter must be finite and non-negative")
        if not 0 <= packetDrop <= 100:
            raise ValueError("packetDrop must be between 0 and 100 percent")
        self.__latency, self.__jitter, self.__drop = latency, jitter, packetDrop
        return self

    def hasPeerProperties(self) -> bool:
        """Return whether any destination has an individual link property."""
        return bool(self.__latency_peer or self.__jitter_peer or self.__drop_peer)

    def _checkPeer(self, peer: Interface):
        if peer is self or peer.getNet() is not self.__network:
            raise ValueError("peer must be another interface on the same network")

    def setLatency(self, peer: Interface, latency: float) -> Interface:
        """Set the outgoing one-way delay to peer in milliseconds."""
        self._checkPeer(peer)
        if not isfinite(latency) or latency < 0:
            raise ValueError("latency must be finite and non-negative")
        self.__latency_peer[peer] = float(latency)
        return self

    def getLatency(self, peer: Interface | None = None) -> float:
        return self.__latency_peer.get(peer, self.__latency)

    def setJitter(self, peer: Interface, jitter: float) -> Interface:
        """Store computed jitter in milliseconds, not the profile percentage."""
        self._checkPeer(peer)
        if not isfinite(jitter) or jitter < 0:
            raise ValueError("jitter must be finite and non-negative")
        self.__jitter_peer[peer] = float(jitter)
        return self

    def getJitter(self, peer: Interface | None = None) -> float:
        return self.__jitter_peer.get(peer, self.__jitter)

    def setPacketDrop(self, peer: Interface, drop: float) -> Interface:
        """Set the outgoing random packet loss percentage."""
        self._checkPeer(peer)
        if not 0 <= drop <= 100:
            raise ValueError("drop must be between 0 and 100 percent")
        self.__drop_peer[peer] = float(drop)
        return self

    def getPacketDrop(self, peer: Interface | None = None) -> float:
        return self.__drop_peer.get(peer, self.__drop)

    def _setTrafficControlMac(self, mac: str) -> None:
        self.__trafficControlMac = mac

    def getTrafficControlMac(self) -> str | None:
        """Return the locally administered MAC assigned by TrafficControl, if any."""
        return self.__trafficControlMac

    def getNet(self) -> Network:
        """!
        @brief Get the network that this interface attached to.

        @returns network.
        """
        return self.__network

    def setAddress(self, address: IPv4Address) -> Interface:
        """!
        @brief Set IPv4 address of this interface.

        @param address address.

        @returns self, for chaining API calls.
        """
        self.__address = address

        return self

    def getAddress(self) -> IPv4Address:
        """!
        @brief Get IPv4 address of this interface.

        @returns address.
        """
        return self.__address

    def print(self, indent: int) -> str:
        out = ' ' * indent
        out += 'Interface:\n'

        indent += 4
        out += ' ' * indent
        out += 'Connected to: {}\n'.format(self.__network.getName())
        out += ' ' * indent
        out += 'Address: {}\n'.format(self.__address)
        out += ' ' * indent
        out += 'Link Properties: {}\n'.format(self.__address)

        indent += 4
        out += ' ' * indent
        out += 'Added Latency: {} ms\n'.format(self.__latency)
        out += ' ' * indent
        out += 'Egress Bandwidth Limit: {} bps\n'.format('unlimited' if self.__bandwidth <= 0 else self.__bandwidth)

        return out

class Node(Printable, Registrable, Configurable, Vertex, Customizable):
    """!
    @brief Node base class.

    This class represents a generic node.
    """

    __name: str
    __base_system: SystemProfile
    __asn: int
    __scope: str
    __role: NodeRole
    __is_bgp_speaker: bool
    __classes: List[str]
    __label: Dict[str, str]
    __interfaces: List[Interface]
    __files: Dict[str, File]
    __imported_files: Dict[str, str]
    __softwares: Set[str]
    __build_commands: List[str]
    __build_commands_at_end: List[str]
    __docker_cmds: List[str]
    __start_commands: List[Tuple[str, bool]]
    __post_config_commands: List[Tuple[str, bool]]
    __ports: List[Tuple[int, int, str]]
    __privileged: bool

    __configured: bool
    __pending_nets: List[Tuple[str, str]]

    # Dict of (peername, peerasn) -> (localaddr, netname, netProperties) -- netProperties = (latency, bandwidth, packetDrop, MTU)
    __xcs: Dict[Tuple[str, int], Tuple[IPv4Interface, str, Tuple[int,int,float,int]]]

    __custom_vols: List[BaseVolume]
    __name_servers: List[str]

    __geo: Tuple[float,float,str] # (Latitude,Longitude,Address) -- optional parameter that contains the geographical location of the Node
    __note: str # optional parameter that contains a note about the Node

    def __init__(self, name: str, role: NodeRole, asn: int, scope: str = None):
        """!
        @brief Node constructor.

        @name name name of this node.
        @param role role of this node.
        @param asn network that this node belongs to.
        @param scope scope of the node, if not asn.
        """
        super().__init__()

        self.__interfaces = []
        self.__files = {}
        self.__imported_files = {}
        self.__asn = asn
        self.__role = role
        self.__is_bgp_speaker = False
        self.__name = name
        self.__classes = []
        self.__label = {}
        self.__scope = scope if scope != None else str(asn)
        self.__softwares = set()
        self.__build_commands = []
        self.__build_commands_at_end = []
        self.__docker_cmds = []
        self.__start_commands = []
        self.__post_config_commands = []
        self.__ports = []
        self.__privileged = False
        self.__base_system = BaseSystem.DEFAULT

        self.__pending_nets = []
        self.__xcs = {}
        self.__configured = False

        self.__custom_vols = []

        for soft in DEFAULT_SOFTWARE:
            self.__softwares.add(soft)

        self.__name_servers = []
        self.__host_names = [f"{self.__scope}-{self.__name}"]

        self.__geo = None
        self.__note = None


    def scope(self)-> Scope:
        return Scope(ScopeTier.Node,
                     node_type=ScopeType.from_node(self),
                     node_id=self.getName(),
                     as_id=self.getAsn())

    def handDown(self, other: Customizable):
        """!@brief nodes are atomic (not further decomposable)"""
        raise NotImplementedError
    # maybe add method 'requiresEnvsubst()' here that checks if there is an option set,
    # which has OptionMode.RUN_TIME




    def configure(self, emulator: Emulator):
        """!
        @brief configure the node. This is called when rendering.

        NICs will be setup during the configuring process. No new interfaces
        can be added after configuration.

        @param emulator Emulator object to use to configure.
        """
        assert not self.__configured, 'Node already configured.'
        assert not self.__asn == 0, 'Virtual physical node must not be used in render/configure'

        self.__configured = True
        reg = emulator.getRegistry()

        for (netname, address) in self.__pending_nets:

            hit = False

            if reg.has(self.__scope, "net", netname):
                hit = True
                self.__joinNetwork(reg.get(self.__scope, "net", netname), address)

            if not hit and reg.has("ix", "net", netname):
                hit = True
                self.__joinNetwork(reg.get("ix", "net", netname), address)
                if issubclass(self.__class__, Router):
                    self.setBorderRouter(True)

            if not hit and reg.has("seedemu", "net", netname):
                hit = True
                self.__joinNetwork(reg.get("seedemu", "net", netname), address)

            assert hit, 'no network matched for name {}'.format(netname)

        for (peername, peerasn) in list(self.__xcs.keys()):
            peer: Node = None

            if reg.has(str(peerasn), 'rnode', peername): peer = reg.get(str(peerasn), 'rnode', peername)
            elif reg.has(str(peerasn),'brdnode',peername): peer = reg.get(str(peerasn),'brdnode', peername)
            elif reg.has(str(peerasn), 'hnode', peername): peer = reg.get(str(peerasn), 'hnode', peername)
            else: assert False, 'as{}/{}: cannot xc to node as{}/{}: no such node'.format(self.getAsn(), self.getName(), peerasn, peername)

            (peeraddr, netname, (peerLatency, peerBandwidth, peerPacketDrop, peerMTU)) = peer.getCrossConnect(self.getAsn(), self.getName())
            (localaddr, _, (latency, bandwidth, packetDrop, mtu)) = self.__xcs[(peername, peerasn)]
            assert localaddr.network == peeraddr.network, 'as{}/{}: cannot xc to node as{}/{}: {}.net != {}.net'.format(self.getAsn(), self.getName(), peerasn, peername, localaddr, peeraddr)
            assert (peerLatency == latency and peerBandwidth == bandwidth and peerPacketDrop == packetDrop and peerMTU == mtu), 'as{}/{}: cannot xc to node as{}/{}: because link properties (({},{},{},{}) -- ({},{},{},{})) dont match'.format(self.getAsn(), self.getName(), peerasn, peername, latency, bandwidth, packetDrop, mtu, peerLatency, peerBandwidth, peerPacketDrop, peerMTU)

            if netname != None:
                self.__joinNetwork(reg.get('xc', 'net', netname), str(localaddr.ip))
                self.__xcs[(peername, peerasn)] = (localaddr, netname, (latency, bandwidth, packetDrop,mtu))
            else:
                # netname = 'as{}.{}_as{}.{}'.format(self.getAsn(), self.getName(), peerasn, peername)
                netname = ''.join(choice(ascii_letters) for i in range(10))
                net = Network(netname, NetworkType.CrossConnect, localaddr.network, direct = False) # TODO: XC nets w/ direct flag?
                net.setDefaultLinkProperties(latency, bandwidth, packetDrop).setMtu(mtu) # Set link properties
                self.__joinNetwork(reg.register('xc', 'net', netname, net), str(localaddr.ip))

                self.__xcs[(peername, peerasn)] = (localaddr, netname, (latency, bandwidth, packetDrop, mtu))
            if issubclass(self.__class__, Router):
                    self.setBorderRouter(True)

        if len(self.__name_servers) == 0:
            return

        self.insertStartCommand(0,': > /etc/resolv.conf')
        for idx, s in enumerate(self.__name_servers, start=1):
            self.insertStartCommand(idx, 'echo "nameserver {}" >> /etc/resolv.conf'.format(s))

    def setNameServers(self, servers: List[str]) -> Node:
        """!
        @brief set recursive name servers to use on this node. Overwrites
        AS-level and emulator-level settings.

        @param servers list of IP addresses of recursive name servers. Set to
        empty list to use default (i.e., do not change, or use
        AS-level/emulator-level settings)

        @returns self, for chaining API calls.
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'

        self.__name_servers = servers

        return self

    def addDockerVolume(self, vol: BaseVolume ):
        """!@brief adds the docker volume to this node's container
            It can be a shared folder, named docker volume or tmpfs
        """
        self.__custom_vols.append(vol )
        return self

    def getDockerVolumes(self):
        """!@brief retrieve any volumes mounted on this node's container"""
        return self.__custom_vols

    def getHostNames(self) -> str:
        """!
        @brief Get all host names for this node.
        @returns node host names.
        """
        return self.__host_names

    def addHostName(self, name: str) -> Node:
        """!
        @brief Add a new host name to this node.
        @param name new host name.
        @returns self, for chaining API calls.
        """
        self.__host_names.append(name)
        return self

    def getLocalIPAddress(self) -> Optional[str]:
        """!
        @brief Get the IP address of the local interface for this node.
            Returns None if node has joined either no local-net or more than one.
        """
        has_single_localnet = list([ ifn.getNet().isDirect() for ifn in self.getInterfaces() ]).count(True) == 1
        if not has_single_localnet: return None
        for iface in self.getInterfaces():
            if iface.getNet().getType() == NetworkType.Local:
                return iface.getAddress()
        return None

    def getNameServers(self) -> List[str]:
        """!
        @brief get configured recursive name servers on this node.

        @returns list of IP addresses of recursive name servers
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'

        return self.__name_servers

    def addPort(self, host: int, node: int, proto: str = 'tcp') -> Node:
        """!
        @brief Add port forwarding.

        @param host port of the host.
        @param node port of the node.
        @param proto protocol.

        @returns self, for chaining API calls.
        """
        self.__ports.append((host, node, proto))

        return self

    def addPortForwarding(self, host: int, node: int, proto:str = 'tcp') -> Node:
        """!
        @brief Achieves the same as the addPort function.
        @brief Keeping addPort to avoid breaking other examples.
        @brief Just a more descriptive name.
        """
        self.__ports.append((host, node, proto))

    def getPorts(self) -> List[Tuple[int, int, str]]:
        """!
        @brief Get port forwardings.

        @returns list of tuple of ports (host, node).

        """
        return self.__ports

    def setPrivileged(self, privileged: bool) -> Node:
        """!
        @brief Set or unset the node as privileged node.

        Some backend like Docker will require the container to be privileged
        in order to do some privileged operations.

        @param privileged (optional) set if node is privileged.

        @returns self, for chaining API calls.
        """
        self.__privileged = privileged

    def isPrivileged(self) -> bool:
        """!
        @brief Test if node is set to privileged.

        @returns True if privileged, False otherwise.
        """
        return self.__privileged

    def setBaseSystem(self, base_system: SystemProfile) -> Node:
        """!
        @brief Set a base_system of a node.

        @param base_system base_system to use.

        @returns self, for chaining API calls.
        """
        if not isinstance(base_system, SystemProfile):
            raise TypeError("base_system must be a SystemProfile")
        self.__base_system = base_system
        return self

    def getBaseSystem(self) -> SystemProfile:
        """!
        @brief Get configured base system on this node.

        @returns base system.
        """
        return self.__base_system

    def __joinNetwork(self, net: Network, address: str = "auto"):
        """!
        @brief Connect the node to a network.
        @param net network to connect.
        @param address (optional) override address assignment.

        @throws AssertionError if network does not exist.
        """

        if address == "auto": _addr = net.assign(self.__role, self.__asn)
        elif address == "dhcp":
            _addr = None
            self.__name_servers = []
            self.addSoftware('isc-dhcp-client')
            self.setFile('dhclient.sh', '''\
            #!/bin/bash
            ip addr flush {iface}
            err=$(dhclient {iface} 2>&1)

            if [ -z "$err" ]
            then
                    echo "dhclient success"
            else
                    filename=$(echo $err | cut -d "'" -f 2)
                    cp $filename /etc/resolv.conf
                    rm $filename
            fi
            '''.format(iface=net.getName()))
            self.appendStartCommand('chmod +x dhclient.sh; ./dhclient.sh')

        else: _addr = IPv4Address(address)

        _iface = Interface(net)
        _iface.setAddress(_addr)

        self.__interfaces.append(_iface)

        net.associate(self)

    def joinNetwork(self, netname: str, address: str = "auto") -> Node:
        """!
        @brief Connect the node to a network.
        @param netname name of the network.
        @param address (optional) override address assignment.

        @returns assigned IP address

        @returns self, for chaining API calls.
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'
        assert not self.__configured, 'Node already configured.'

        self.__pending_nets.append((netname, address))

        return self

    def _getPendingNetworkNames(self) -> tuple[str, ...]:
        """Return the network names requested by joinNetwork() before configuration."""
        return tuple(name for name, _ in self.__pending_nets)

    def updateNetwork(self, netname:str, address: str= "auto") -> Node:
        """!
        @brief Update connection of the node to a network.
        @param netname name of the network.
        @param address (optional) override address assignment.

        @returns assigned IP address

        @returns self, for chaining API calls.
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'

        for pending_netname, pending_address in self.__pending_nets:
            if pending_netname == netname:
                self.__pending_nets.remove((pending_netname, pending_address))

        self.__pending_nets.append((netname, address))

        return self

    def crossConnect(self, peerasn: int, peername: str, address: str, latency: int=0, bandwidth: int=0, packetDrop: float=0, MTU: int=1500) -> Node:
        """!
        @brief create new p2p cross-connect connection to a remote node.
        @param peername node name of the peer node.
        @param peerasn asn of the peer node.
        @param address address to use on the interface in CIDR notation. Must
        be within the same subnet.
        @param latency latency the cross connect network will have
        @param bandwidth bandwidth the cross connect network will have
        @param packetDrop packet drop the cross connect network will have

        @returns self, for chaining API calls.
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'
        assert peername != self.getName() or peerasn != self.getName(), 'cannot XC to self.'
        self.__xcs[(peername, peerasn)] = (IPv4Interface(address), None, (latency,bandwidth,packetDrop,MTU))

    def getCrossConnect(self, peerasn: int, peername: str) -> Tuple[IPv4Interface, str, Tuple[int, int, float, int]]:
        """!
        @brief retrieve IP address for the given peer.
        @param peername node name of the peer node.
        @param peerasn asn of the peer node.

        @returns tuple of IP address and XC network name. XC network name will
        be None if the network has not yet been created. And Tuple with network link properties.
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'
        assert (peername, peerasn) in self.__xcs, 'as{}/{} is not in the XC list.'.format(peerasn, peername)
        return self.__xcs[(peername, peerasn)]

    def getCrossConnects(self) -> Dict[Tuple[str, int], Tuple[IPv4Interface, str, Tuple[int, int, float]]]:
        """!
        @brief get all cross connects on this node.

        @returns dict, where key is (peer node name, peer node asn) and value is (address on interface, netname)
        """
        assert not self.__asn == 0, 'This API is only available on a real physical node.'
        return self.__xcs

    def getName(self) -> str:
        """!
        @brief Get node name.

        @returns name.
        """
        return self.__name

    def getAsn(self) -> int:
        """!
        @brief Get node parent AS ASN.

        @returns asn.
        """
        return self.__asn

    def getRole(self) -> NodeRole:
        """!
        @brief Get role of current node.

        Get role type of current node.

        @returns role.
        """
        return self.__role

    @property
    def isBgpSpeaker(self) -> bool:
        """Whether this node can be selected as a BGP endpoint."""
        return self.__is_bgp_speaker

    def enableBgpSpeaker(self) -> Node:
        """Mark this node as a BGP speaker."""
        self.__is_bgp_speaker = True
        return self

    def appendClassName(self, className:str) -> Node:
        """!
        @brief Append class to a current node

        @returns self, for chaining API calls.
        """
        self.__classes.append(className)

        return self

    def getClasses(self) -> list:
        """!
        @brief Get service of current node

        @returns service
        """

        return self.__classes

    def setClasses(self, classes:list) -> list:
        """!
        @brief Set service of current node

        @returns self for chaining API calls.
        """
        self.__classes = classes
        return self

    def setLabel(self, key:str, value:str) -> Node:
        """!
        @brief Add Label to a current node

        @returns self, for chaining API calls.
        """

        self.__label[key] = value
        return self

    def getLabel(self) -> dict:
        return self.__label

    def getFile(self, path: str) -> File:
        """!
        @brief Get a file object, and create if not exist.

        @param path file path.
        @returns file.
        """
        if path in self.__files: return self.__files[path]
        self.__files[path] = File(path)
        return self.__files[path]

    def getFiles(self) -> List[File]:
        """!
        @brief Get all files.

        @return list of files.
        """
        return self.__files.values()

    def setFile(self, path: str, content: str) -> Node:
        """!
        @brief Set content of the file.

        @param path path of the file. Will be created if not exist, and will be
        override if already exist.
        @param content file content.

        @returns self, for chaining API calls.
        """
        self.getFile(path).setContent(content)

        return self

    def appendFile(self, path: str, content: str) -> Node:
        """!
        @brief Append content to a file.

        @param path path of the file. Will be created if not exist.
        @param content content to append.

        @returns self, for chaining API calls.
        """
        self.getFile(path).appendContent(content)

        return self

    def getImportedFiles(self) -> Dict[str, str]:
        """!
        @brief Get imported files.

        @returns dict of imported files, where key = path of the file in the
        container, value = path of the file on the host.
        """
        return self.__imported_files

    def importFile(self, hostpath: str, containerpath: str) -> Node:
        """!
        @brief Import a file from the host to the container.

        @param hostpath path of the file on the host. (should be absolute to
        prevent issues)
        @param containerpath path of the file in the container.

        @returns self, for chaining API calls.
        """
        self.__imported_files[containerpath] = hostpath

        return self

    def addSoftware(self, name: str) -> Node:
        """!
        @brief Add new software to node.

        @param name software package name.

        Use this to add software to the node. For example, if using the "docker"
        compiler, this will be added as an "apt-get install" line in Dockerfile.

        @returns self, for chaining API calls.
        """
        if ' ' in name:
            for soft in name.split(' '):
                self.__softwares.add(soft)
        else:
            self.__softwares.add(name)

        return self

    def getSoftware(self) -> Set[str]:
        """!
        @brief Get set of software.

        @returns set of softwares.
        """
        return self.__softwares

    def addBuildCommand(self, cmd: str) -> Node:
        """!
        @brief Add new command to build step.

        Use this to add build steps to the node. For example, if using the
        "docker" compiler, this will be added as a "RUN" line in Dockerfile.

        @param cmd command to add.

        @returns self, for chaining API calls.
        """
        self.__build_commands.append(cmd)

        return self

    def addDockerCommand(self, cmd: str) -> Node:
        """!
        @brief Add new docker command to build step (possibly of kind other than RUN).
                Unlike the ones added with addBuildCommands these commands wont be prefixed with RUN,
                but are assumed to be valid Docker Commands by themselves.
        @note don't use this method to ADD or COPY !! See setFile(), appendFile(), importFile() for this
        """
        self.__docker_cmds.append(cmd)
        return self

    def getDockerCommands(self)-> List[str]:
        """!
        @brief retrieve any custom directives for the node's Dockerfile
        """
        return self.__docker_cmds

    def getBuildCommands(self) -> List[str]:
        """!
        @brief Get build commands.

        @returns list of commands.
        """
        return self.__build_commands

    def addBuildCommandAtEnd(self, cmd: str) -> Node:
        """!
        @brief Add new command to build step. These commands will be 
               placed towards the end of the Dockerfile. Initially,
               we didn't have this API, and all the RUN commands
               were placed before COPY. This order caused some problems,
               because sometimes, the RUN command depends on the files
               from the COPY command.

        Use this to add build steps to the node. For example, if using the
        "docker" compiler, this will be added as a "RUN" line in Dockerfile.

        @param cmd command to add.

        @returns self, for chaining API calls.
        """
        self.__build_commands_at_end.append(cmd)

        return self

    def getBuildCommandsAtEnd(self) -> List[str]:
        """!
        @brief Get build commands

        @returns list of commands.
        """
        return self.__build_commands_at_end

    def insertStartCommand(self, index: int, cmd: str, fork: bool = False) -> Node:
        """!
        @brief Add new command to start script.

        The command should not be a blocking command. If you need to run a
        blocking command, set fork to true and fork it to the background so
        that it won't block the execution of other commands.

        Use this to add start steps to the node. For example, if using the
        "docker" compiler, this will be added to start.sh.

        @param index index to insert command in.
        @param cmd command to add.
        @param fork (optional) fork to command to background?

        @returns self, for chaining API calls.
        """
        self.__start_commands.insert(index, (cmd, fork))

        return self

    def appendStartCommand(self, cmd: str, fork: bool = False, isPostConfigCommand = False) -> Node:
        """!
        @brief Add new command to start script.

        The command should not be a blocking command. If you need to run a
        blocking command, set fork to true and fork it to the background so
        that it won't block the execution of other commands.

        @param cmd command to add.
        @param fork (optional) fork to command to background?
        @param isPostConfigCommand indicates that the command is executed after the basic configuration.

        Use this to add start steps to the node. For example, if using the
        "docker" compiler, this will be added to start.sh.

        @returns self, for chaining API calls.
        """
        if isPostConfigCommand:
            self.__post_config_commands.append((cmd, fork))
        else:
            self.__start_commands.append((cmd, fork))

        return self

    def getPostConfigCommands(self) -> List[Tuple[str, bool]]:
        """!
        @brief Get user start commands.

        @returns list of tuples, where the first element is command, and the
        second element indicates if this command should be forked.
        """
        return self.__post_config_commands

    def getStartCommands(self) -> List[Tuple[str, bool]]:
        """!
        @brief Get start commands.

        @returns list of tuples, where the first element is command, and the
        second element indicates if this command should be forked.
        """
        return self.__start_commands

    def getInterfaces(self) -> List[Interface]:
        """!
        @brief Get list of interfaces.

        @returns list of interfaces.
        """
        return self.__interfaces

    def addSharedFolder(self, nodePath: str, hostPath: str, **kwargs) -> Node:
        """!
        @@brief Add a new shared folder between the node and host.

        @param nodePath path to the folder inside the container.
        @param hostPath path to the folder on the emulator host node.
        @param kwargs any other docker volume options i.e. 'readonly'

        @returns self, for chaining API calls.
        """
        # bind mounts are never named!
        self.__custom_vols.append(  BaseVolume(source=hostPath, target=nodePath, type='bind', **kwargs) )

        return self

    def addPersistentStorage(self, path: str, name: str=None, **kwargs) -> Node:
        """!
        @brief Add persistent storage to node.

        Nodes usually start fresh when you re-start them. This allow setting a
        directory where data will be persistent.

        @param path path to put the persistent storage folder in the container.
        @param name if specified a named-volume is created.
            By specifying the same name on multiple nodes
            the volume is effectively shared between those containers.
        @param kwargs any other docker volume options i.e. 'readonly'

        @returns self, for chaining API calls.
        """

        if name == None: # generate random name for anonymus volume
            name = ''.join(random.choice(string.ascii_lowercase) for i in range(6))

        self.__custom_vols.append(  BaseVolume(target=path, type='volume', name=name, source=name, **kwargs) )

        return self

    def setGeo(self, Lat: float, Long: float, Address: str="") -> Node:
        """!
        @brief Set geographical location of the Node

        @param Lat Latitude
        @param Long Longitude
        @param Address Address

        @returns self, for chaining API calls.
        """
        self.__geo = (Lat, Long, Address)
        return self

    def getGeo(self) -> Optional[Tuple[float,float,str]]:
        """!
        @brief Get geographical location of the Node

        @returns Tuple (Latitude, Longitude, Address)
        """
        return self.__geo

    def setNote(self, note: str) -> Node:
        """!
        @brief Set a note about the Node

        @param note Note

        @returns self, for chaining API calls.
        """
        self.__note = note
        return self

    def getNote(self) -> Optional[str]:
        """!
        @brief Get a note about the Node

        @returns Note
        """
        return self.__note

    def copySettings(self, node: Node):
        """!
        @brief copy settings from another node.

        @param node node to copy from.
        """
        if node.getDisplayName() != None: self.setDisplayName(node.getDisplayName())
        if node.getDescription() != None: self.setDescription(node.getDescription())
        if node.getClasses()     != None: self.setClasses(node.getClasses())

        # TODO:
        # It is called in Emulator::render
        # Render steps are (1) Render Base, (2) Get pending targets(vnode name) from Service layers,
        # (3) Resolve bindings for all vnodes, (4) Applying changes made to virtual physical nodes to real physical nodes,
        # (5) Render Services.
        # copySettings is called in the step (4) and the base system is replaced when in the step (5)
        # if node.getBaseSystem() != None : self.setBaseSystem(node.getClasses())

        for (h, n, p) in node.getPorts(): self.addPort(h, n, p)
        for v in node.getDockerVolumes(): self.addDockerVolume(v)
        for (c, f) in node.getStartCommands(): self.appendStartCommand(c, f)
        # for (c, f) in node.getUserStartCommands(): self.appendUserStartCommand(c, f)
        for c in node.getBuildCommands(): self.addBuildCommand(c)
        for s in node.getSoftware(): self.addSoftware(s)

        for file in node.getFiles():
            (path, content) = file.get()
            self.setFile(path, content)


    def print(self, indent: int) -> str:
        out = ' ' * indent
        out += 'Node {}:\n'.format(self.__name)

        indent += 4
        out += ' ' * indent
        out += 'Role: {}\n'.format(self.__role)
        out += ' ' * indent

        out += 'Interfaces:\n'
        for interface in self.__interfaces:
            out += interface.print(indent + 4)

        out += ' ' * indent
        out += 'Files:\n'
        for file in self.__files.values():
            out += file.print(indent + 4)

        out += ' ' * indent
        out += 'Software:\n'
        indent += 4
        for software in self.__softwares:
            out += ' ' * indent
            out += '{}\n'.format(software)
        indent -= 4

        out += ' ' * indent
        out += 'Additional Build Commands:\n'
        indent += 4
        for cmd in self.__build_commands:
            out += ' ' * indent
            out += '{}\n'.format(cmd)
        for cmd in self.__build_commands_at_end:
            out += ' ' * indent
            out += '{}\n'.format(cmd)
        indent -= 4

        out += ' ' * indent
        out += 'Additional Start Commands:\n'
        indent += 4
        for (cmd, fork) in self.__start_commands:
            out += ' ' * indent
            out += '{}{}\n'.format(cmd, ' (fork)' if fork else '')

        for (cmd, fork) in self.__post_config_commands:
            out += ' ' * indent
            out += '{}{}\n'.format(cmd, ' (fork)' if fork else '')
        indent -= 4

        return out

RouterFileTemplates: Dict[str, str] = {}

RouterFileTemplates["protocol"] = """\
protocol {protocol} {name} {{{body}}}
"""

RouterFileTemplates["pipe"] = """\
protocol pipe {{
    table {src};
    peer table {dst};
    import {importFilter};
    export {exportFilter};
}}
"""

RouterFileTemplates['rw_configure_script'] = '''\
#!/bin/bash
'''

fill_placeholder = """\
gw="`ip rou show default | cut -d' ' -f3`"
if [ -z "$gw" ]; then

    #line=$(<"/ifinfo.txt")
    line=$(grep '^000_svc:' "/ifinfo.txt")
    if [ -z "$line" ]; then
        echo "Error: Could not find 000_svc in /ifinfo.txt" >&2
        exit 1
    fi
    ip_portion=$(echo "$line" | cut -d':' -f2)
    ip_only=$(echo "$ip_portion" | cut -d'/' -f1)
    docker_host="${ip_only%.*}.1"
    if [ -z "$docker_host"]; then
        echo "Error: Could not determine the default route required to configure BIRD." >&2
        exit 1;
    else
        gw="$docker_host";
    fi
fi
sed -i 's/!__default_gw__!/'"$gw"'/g' /etc/bird/bird.conf
exit 0
"""

class Router(Node):
    """!
    @brief Node extension class.

    Nodes with routing install will be replaced with this to get the extension
    methods.
    """

    __loopback_address: str
    __is_border_router: bool
    __is_bgp_rr: bool
    __bgp_cluster_id: Optional[str]
    __routing_backend: str
    __static_announcements: Optional[List[str]] = None
    __bgp_role: Optional[str]
    __disabled_control_planes: Set[str]
    __extensions: Dict[str, RouterExtension]

    def __init__(self, name: str, role: NodeRole, asn: int, scope: str = None, routingBackend: str = "bird"):
        self.__is_border_router = False
        self.__loopback_address = None
        self.__is_bgp_rr = False
        self.__bgp_cluster_id = None
        self.__routing_backend = "bird"
        self.__bgp_role = None
        self.__disabled_control_planes = set()
        self.__extensions = {}
        super().__init__(name, role, asn, scope)
        self.enableBgpSpeaker()
        self.setRoutingBackend(routingBackend)

    def setBgpRole(self, role: str) -> Router:
        """!
        @brief Set this router's BGP participation role.

        This does not change the structural NodeRole. It is an AS-level routing
        hint used by iBGP designs such as edge-only BGP with a BGP-free core.

        @param role edge or core.

        @returns self, for chaining API calls.
        """
        value = str(role or "").strip().lower()
        assert value in ROUTER_BGP_ROLES, "unsupported BGP role: {}. valid values: {}".format(
            role, sorted(ROUTER_BGP_ROLES)
        )
        self.__bgp_role = value
        self.setLabel("seedemu_bgp_role", value)
        return self

    def getBgpRole(self) -> Optional[str]:
        """!
        @brief Get this router's optional BGP participation role.

        @returns role name, or None if no role was set.
        """
        return self.__bgp_role

    def disableControlPlane(self, protocol: str) -> Router:
        """!
        @brief Disable a protocol-layer participation hint on this router.

        The first supported flag is ibgp. It lets new opt-in iBGP modes exclude
        a specific router without changing AS-wide legacy defaults.

        @param protocol protocol participation flag to disable.

        @returns self, for chaining API calls.
        """
        value = str(protocol or "").strip().lower()
        assert value in {"ibgp"}, "unsupported router control-plane disable flag: {}".format(protocol)
        self.__disabled_control_planes.add(value)
        self.setLabel("seedemu_control_plane_disabled_{}".format(value), "true")
        return self

    def isControlPlaneDisabled(self, protocol: str) -> bool:
        """!
        @brief Check whether a protocol-layer participation hint is disabled.
        """
        return str(protocol or "").strip().lower() in self.__disabled_control_planes

    def getDisabledControlPlanes(self) -> Set[str]:
        """!
        @brief Get disabled protocol-layer participation hints.
        """
        return set(self.__disabled_control_planes)

    def makeRouteReflector(self, is_rr: bool = True) -> Router:
        """!
        @brief Mark this router as an iBGP Route Reflector.

        @param is_rr whether this router should act as a Route Reflector.

        @returns self, for chaining API calls.
        """
        self.__is_bgp_rr = is_rr
        return self

    def joinBgpCluster(self, cluster_id: str) -> Router:
        """!
        @brief Assign this router to an iBGP Route Reflector cluster.

        @param cluster_id cluster ID previously registered on the AS.

        @returns self, for chaining API calls.
        """
        self.__bgp_cluster_id = cluster_id
        return self

    def getBgpClusterId(self) -> Optional[str]:
        """!
        @brief Get the configured Route Reflector cluster ID.

        @returns cluster ID, or None if the router uses the default cluster.
        """
        return self.__bgp_cluster_id

    def isRouteReflector(self) -> bool:
        """!
        @brief Check whether this router is configured as a Route Reflector.

        @returns True if the router acts as an iBGP Route Reflector.
        """
        return self.__is_bgp_rr

    def hasExtension(self, name: str) -> bool:
        return name in self.__extensions

    def installExtension(self, extn: RouterExtension):
        if not extn.name() in self.__extensions:
            extn.set_node(self)
            self.__extensions[extn.name()] = extn

    def __getattr__(self, name):
        if '__' in name:
            raise AttributeError(f"Router object has no attribute '{name}' nor any matching extension")
        # delegate to extension
        for _, e in self.__extensions.items():
            if hasattr(e, name): return getattr(e, name)

        raise AttributeError(f"Router object has no attribute '{name}' nor any matching extension")

    def getRole(self) -> NodeRole:
        return NodeRole.BorderRouter if self.__is_border_router else super().getRole()

    def setBorderRouter(self, is_border_router=True):
        self.__is_border_router = is_border_router
        return

    def isBorderRouter(self):
        return self.__is_border_router

    def setRoutingBackend(self, backend: str) -> Router:
        """!
        @brief Set the full routing daemon backend for this router.

        @param backend routing backend. Supported values are bird and frr.
        ExaBGP is installed as a service speaker, not as a router backend.

        @returns self, for chaining API calls.
        """
        value = str(backend or "bird").strip().lower() or "bird"
        assert value in {"bird", "frr"}, "unsupported routing backend: {}".format(backend)
        self.__routing_backend = value
        self.setLabel("seedemu_routing_backend", value)
        self.setLabel("seedemu_bgp_backend", value)
        return self

    def getRoutingBackend(self) -> str:
        """!
        @brief Get the full routing daemon backend for this router.

        @returns backend name.
        """
        return self.__routing_backend

    def addStaticAnnouncement(self, prefix: str) -> Router:
        """Originate an IPv4 prefix using the router's local BGP policy."""
        if super().getRole() == NodeRole.RouteServer:
            raise ValueError("An IX route server cannot originate static announcements")
        network = ip_network(prefix, strict=False)
        if network.version != 4:
            raise ValueError("addStaticAnnouncement supports IPv4 prefixes only")
        # Registration clears metadata, so keep declarations on the router itself.
        if self.__static_announcements is None:
            self.__static_announcements = []
        normalized = str(network)
        if normalized not in self.__static_announcements:
            self.__static_announcements.append(normalized)
        return self

    def getStaticAnnouncements(self) -> List[str]:
        """Return a copy of the prefixes in declaration order."""
        return list(self.__static_announcements or [])

    def setLoopbackAddress(self, address: str):
        """!
        @brief Set loopback address.

        @param address address.
        """
        self.__loopback_address = address

    def getLoopbackAddress(self) -> str:
        """!
        @brief Get loopback address.

        @returns address.
        """
        return self.__loopback_address

    def addProtocol(self, protocol: str, name: str, body: str) -> Router:
        """!
        @brief Add a new protocol to BIRD on the given node.

        @param protocol protocol type. (e.g., bgp, ospf)
        @param name protocol name.
        @param body protocol body.

        @returns self, for chaining API calls.
        """
        self.appendFile("/etc/bird/bird.conf", RouterFileTemplates["protocol"].format(
            protocol = protocol,
            name = name,
            body = body
        ))

        return self

    def addTablePipe(self, src: str, dst: str = 'master4', importFilter: str = 'none', exportFilter: str = 'all', ignoreExist: bool = True) -> Router:
        """!
        @brief add a new routing table pipe.

        @param src src table.
        @param dst (optional) dst table (default: master4)
        @param importFilter (optional) filter for importing from dst table to src table (default: none)
        @param exportFilter (optional) filter for exporting from src table to dst table (default: all)
        @param ignoreExist (optional) assert check if table exists. If true, error is silently discarded.

        @throws AssertionError if pipe between two tables already exist and ignoreExist is False.

        @returns self, for chaining API calls.
        """
        meta = self.getAttribute('__routing_layer_metadata', {})
        if 'pipes' not in meta: meta['pipes'] = {}
        pipes = meta['pipes']
        if src not in pipes: pipes[src] = []
        if dst in pipes[src]:
            assert ignoreExist, 'pipe from {} to {} already exist'.format(src, dst)
            return
        pipes[src].append(dst)
        self.appendFile('/etc/bird/bird.conf', RouterFileTemplates["pipe"].format(
            src = src,
            dst = dst,
            importFilter = importFilter,
            exportFilter = exportFilter
        ))

        return self

    def addTable(self, tableName: str) -> Router:
        """!
        @brief Add a new routing table to BIRD on the given node.

        @param tableName name of the new table.

        @returns self, for chaining API calls.
        """
        meta = self.getAttribute('__routing_layer_metadata', {})
        if 'tables' not in meta: meta['tables'] = []
        tables = meta['tables']
        if tableName not in tables: self.appendFile('/etc/bird/bird.conf', 'ipv4 table {};\n'.format(tableName))
        tables.append(tableName)

        return self

class RouterExtension():
    """!@brief Extensions are arbitrary additions to a Routers interface
        (and class members) similar to Golang composition
    """
    _node: 'Node'

    def __init__(self):
        self._node = None

    def set_node(self, node: 'Node'):
        self._node = node

    def get_node(self) -> 'Node':
        return self._node

    def name(self) -> str:
        pass

class RealWorldRouter(RouterExtension):
    """!
    @brief RealWorldRouter class.

    This class extends the router node to supporting routing prefix to real
    world.

    @todo real world access.
    """

    __realworld_routes: List[Tuple[str, Optional[List[str]]]]
    __sealed: bool
    __hide_hops: bool

    def name(self) -> str:
        return 'RealWorldRouter'

    def initRealWorld(self, hideHops: bool):
        """!
        @brief init RealWorldRouter.
        """
        if hasattr(self, '__sealed'): return
        self.__realworld_routes = []
        self.__sealed = False
        self.__hide_hops = hideHops
        self.get_node().addSoftware('iptables')

    def addRealWorldRoute(self, prefix: str, route_clientele: str = None) -> 'Node':
        """!
        @brief Add real world route.

        @param prefix prefix i.e. ['0.0.0.0/1', '128.0.0.0/1'] for the 'real' real whole world global internet
        @param route_clientele the network/s who shall be able to route to the given 'real world' prefix
        @throws AssertionError if sealed.

        @returns self, for chaining API calls.
        """
        assert not self.__sealed, 'Node sealed.'
        self.__realworld_routes.append( (prefix, route_clientele) )

        return self.get_node()

    def getRealWorldRoutes(self) -> List[str]:
        """!
        @brief Get list of real world prefixes.

        @returns list of prefixes.
        """
        return [r for (r, _) in self.__realworld_routes]

    # called in RoutingLayer::render() - That is AFTER ::configure() :)
    # where its been decided if this node has to run BIRD routing daemon
    # because it is connected to more than one local(direct) network
    def seal(self, svc_net: Network):
        """!
        @brief seal the realworld router.

        Use this method to "seal" the router (add static protocol.) No new real
        world routes can be added once the node is sealed.
        """
        if self.__sealed: return
        self.__sealed = True
        if len(self.__realworld_routes) == 0: return
        self.get_node().setFile('/rw_configure_script', RouterFileTemplates['rw_configure_script'])
        # position 0-1 is '/interface_setup' (and chmod +x)
        self.get_node().insertStartCommand(2, 'if ! /rw_configure_script; then echo "rw_configure failed"; exit 1; fi')
        self.get_node().insertStartCommand(2, 'chmod +x /rw_configure_script')

        for prefix, route_clientele in self.__realworld_routes:
            if route_clientele != None:
                if isinstance(route_clientele, list):
                    for src in route_clientele:
                        self.get_node().appendFile('/rw_configure_script', 'iptables -t nat -A POSTROUTING -d {} -s {} -j MASQUERADE\n'.format(prefix, src))
                else:
                    self.get_node().appendFile('/rw_configure_script', 'iptables -t nat -A POSTROUTING -d {} -s {} -j MASQUERADE\n'.format(prefix, route_clientele))
            # nat matched only
            else:
                self.get_node().appendFile('/rw_configure_script', 'iptables -t nat -A POSTROUTING -d {} -j MASQUERADE\n'.format(prefix))

            if self.__hide_hops:
                # remove realworld hops
                self.get_node().appendFile('/rw_configure_script', 'iptables -t mangle -A POSTROUTING -d {} -j TTL --ttl-set 64\n'.format(prefix))

        # not all Routers run a dynamic routing daemon(BIRD) ...
        # some might run SCION BR instead
        if 'bird2' in self.get_node().getSoftware():
            # if this check is too dirty/hacky, we could use Attributes like in: "if hasattr(self, '__sealed'):" but this is still hacky
        
            self.get_node().appendFile('/rw_configure_script', fill_placeholder)

            self.get_node().addTable('t_rw')
            statics = '\n    ipv4 { table t_rw; import all; };\n    route ' + ' via !__default_gw__!;\n    route '.join(self.getRealWorldRoutes())
            statics += ' via !__default_gw__!;\n'
            self.get_node().addProtocol('static', 'real_world', statics)
            self.get_node().addTablePipe('t_rw', 't_bgp', exportFilter = 'filter { bgp_large_community.add(LOCAL_COMM); bgp_local_pref = 40; accept; }')
            # self.addTablePipe('t_rw', 't_ospf') # TODO
        else:
            # everything that is not destined to a prefix in the simulation must be for the 'real world'
            host_gw = svc_net.getPrefix().network_address + 1
            # apparently rw_configure_script is executed even before the interface setup script -> 000_svc is unknown
            self.get_node().appendFile('/rw_configure_script', 'ip route add default via {} dev {}'.format(host_gw, svc_net.getName()))
            #self.appendStartCommand('ip route add default via {} dev {}'.format(host_gw, svc_net.getName()))

    '''
    def print(self, indent: int) -> str:
        out = super().print(indent)
        indent += 4

        out += ' ' * indent
        out += 'Real-world prefixes:\n'

        indent += 4
        for prefix in self.__realworld_routes:
            out += ' ' * indent
            out += '{}\n'.format(prefix)


        return out
    '''

def promote_to_real_world_router(node: Node, hideHops: bool):
    """!@brief Dynamically inject RealWorldRouterMixin into a Node instance
                to augment it by RealWorld routing capabilities
    """
    extn = RealWorldRouter()

    node.installExtension(extn)
    extn.initRealWorld(hideHops)
    return node

class ScionRouter(RouterExtension):
    """!
    @brief Extends Router nodes for SCION routing.

    SCION border router nodes will be replaced with this class during ScionRouting
    layer configuration.
    """

    __interfaces: Dict[int, Dict]  # IFID to interface
    __next_port: int               # Next free UDP port
    def name(self) -> str:
        return 'ScionRouter'
    # Never been used anyway
    #def __init__(self):
    #   super().__init__()
    #   self.initScionRouter()

    def initScionRouter(self):
        self.__interfaces = {}
        self.__next_port = 50000

    def addScionInterface(self, ifid: int, iface: Dict) -> None:
        """!
        @brief Add a SCION interface to the border router.

        @param ifid Interface ID of the new interface.
        @param iface Interface definition.
        """
        assert ifid not in self.__interfaces, f"interface {ifid} already exists"
        self.__interfaces[ifid] = iface

    def getScionInterface(self, ifid: int) -> Dict:
        """!
        @brief Retrieve an existing interface.

        @param ifid Interface ID to look up.
        @throws AssertionError if the interface does not exist.
        """
        assert ifid in self.__interfaces, f"interface {ifid} does not exist"
        return self.__interfaces[ifid]

    def getScionInterfaces(self) -> Dict[int, Dict]:
        """!
        @brief Get all border router interfaces.
        @returns IFIDs and interface declarations for border router.
        """
        return self.__interfaces

    def getNextPort(self) -> int:
        """!
        @brief Get the next free UDP port. Called during configuration.
        """
        port = self.__next_port
        self.__next_port += 1
        return port

    def print(self, indent: int) -> str:
        """mostly for debug """
        out = self.get_node().print(indent)
        indent += 4

        out += ' ' * indent
        out += 'SCION border router'
        return out

def promote_to_scion_router(node: Node):
    """!@brief Dynamically inject ScionRouterMixin into a Node instance"""

    if not node.hasExtension('ScionRouter'):# Prevent double-mixing
        extn = ScionRouter()
        extn.initScionRouter()
        node.installExtension(extn)
    return node
