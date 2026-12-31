from __future__ import annotations
from seedemu.core import AutonomousSystem, InternetExchange, AddressAssignmentConstraint, Node, Graphable, Emulator, Layer
from typing import Dict, List
from seedemu.options.Sysctl import SysctlOpts

BaseFileTemplates: Dict[str, str] = {}

# Keep the shebang at byte zero and preserve Bash and jq escapes verbatim.
BaseFileTemplates["interface_setup_script"] = r"""#!/bin/bash
# Shared by Docker and Kubernetes. The optional path allows testing a staged file.
ifinfo=${1:-/ifinfo.txt}

# Base writes the five original fields even when no link effects were requested.
# Keep the kernel's queues in that case. Python may serialize zero as 0 or 0.0.
apply_legacy() {
    local dev=$1 latency=$2 bw=$3 loss=${4:-0}
    local zero='^[+-]?0+([.]0+)?$'
    if [[ $latency =~ $zero && $bw =~ $zero && $loss =~ $zero ]]; then
        return 0
    fi
    # Preserve the original per-interface TBF + NetEm for nonzero link settings.
    if [[ $bw =~ $zero ]]; then bw=1000000000000; fi
    tc qdisc add dev "$dev" root handle 1:0 tbf rate "${bw}bit" buffer 1000000 limit 1000
    tc qdisc add dev "$dev" parent 1:0 handle 10: netem delay "${latency}ms" loss "${loss}%"
}

cidr_to_net() {
    ipcalc -n "$1" | awk '$1 == "Network:" {print $2}'
}

# NetEm attaches either to the interface root or to a single peer's PRIO band.
#共用时延和丢包命令
add_netem() {
    local dev=$1 latency_us=$2 jitter_us=$3 loss=$4
    shift 4
    local -a delay=("${latency_us}us")
    if (( jitter_us > 0 )); then
        delay+=("${jitter_us}us" distribution normal)
    fi
    tc qdisc add dev "$dev" "$@" netem delay "${delay[@]}" loss random "${loss}%"
}
#整个接口共用参数的tc设置
apply_interface_tc() {
    local dev=$1 latency=$2 jitter=$3 loss=$4
    local latency_us jitter_us
    # Profile times in ifinfo.txt are milliseconds. Keep sub-ms precision.
    read -r latency_us jitter_us < <(awk -v l="$latency" -v j="$jitter" \
        'BEGIN {print int(l * 1000 + 0.5), int(j * 1000 + 0.5)}')
    add_netem "$dev" "$latency_us" "$jitter_us" "$loss" root
}

# One PRIO queue holds 15 peers plus a final band for unmatched frames
# (including broadcast ARP) or for the next group of peers.
#给一组peer添加tc设置
add_peer_group() {
    #创建根队列
    local dev=$1 handle=$2 parent=$3
    shift 3
    local count=$# major i row mac latency_us jitter_us loss classid child
    local -a attach=(root) priomap=()
    if [[ -n "$parent" ]]; then attach=(parent "$parent"); fi
    printf -v major '%x:' "$handle"

    # priomap uses zero-based band indices. Class IDs start at one.
    for ((i=0; i<16; i++)); do priomap+=("$count"); done
    tc qdisc add dev "$dev" "${attach[@]}" handle "$major" prio \
        bands "$((count+1))" priomap "${priomap[@]}" #tc qdisc add dev fiber root handle 10: prio bands 3 priomap 2 2 2 2 2 2 2 2 2 2 2 2 2 2 2 2 创建根队列和分支
    #
    i=1
    for row in "$@"; do
        IFS=$'\t' read -r mac latency_us jitter_us loss <<< "$row"
        printf -v classid '%s%x' "$major" "$i"
        printf -v child '%x:' "$((handle+i))"
        add_netem "$dev" "$latency_us" "$jitter_us" "$loss" parent "$classid" handle "$child" #tc qdisc add dev fiber parent 10:1 handle 11: netem delay 5557us 556us distribution normal loss random 1.0551015883632004% 为peer添加netem
        tc filter add dev "$dev" parent "$major" protocol all pref "$i" \
            flower dst_mac "$mac" classid "$classid" #tc filter add dev fiber parent 10: protocol all pref 1 flower dst_mac 02:5e:00:00:00:02 classid 10: 为peer 添加过滤规则，指定怎么样的流量经过这个netem
        ((++i))
    done
}

apply_peer_tc() {
    local dev=$1 peers=$2 rows offset handle=16 parent=""
    local -a group_rows
    # Decode the entire array once. An empty array means there is no peer.
    #解析peer JSON数组，提取mac、latency、jitter、drop字段，转换为tsv格式
    rows=$(jq -r '
        if type != "array" then error("expected a peer array") else .[] end |
        [.mac, (.latency * 1000 | round), (.jitter * 1000 | round), .drop] | @tsv
    ' <<< "$peers")
    [[ -n "$rows" ]] || return 0
    mapfile -t group_rows <<< "$rows"

    #最多选15行交给add_peer_group处理，group_rows是一个哈希数组，记录mac,时延，抖动，丢包率，作为独立参数交给add_peer_group
    for ((offset=0; offset<${#group_rows[@]}; offset+=15)); do
        add_peer_group "$dev" "$handle" "$parent" "${group_rows[@]:offset:15}"
        # The next group hangs off band 16 (hex 10) of this full group.
        printf -v parent '%x:10' "$handle"
        ((handle+=16))
    done
}

# name:prefix:latencyMs:bandwidthBps:lossPct[:jitterMs[:peers]]
# The last read variable keeps every colon in the JSON, including MAC addresses.
apply_traffic_control() {
    local name prefix latency bw loss jitter peers
    IFS=: read -r name prefix latency bw loss jitter peers <<< "$1"
    if [[ -n "$peers" ]]; then
        apply_peer_tc "$name" "$peers"
    elif [[ -n "$jitter" ]]; then
        # A literal zero is a uniform profile. Only a missing field is legacy.
        apply_interface_tc "$name" "$latency" "$jitter" "$loss"
    else
        apply_legacy "$name" "$latency" "$bw" "$loss"
    fi
}

# Index the live devices by exact IPv4 prefix. Multiple addresses in the
# same subnet should not trigger a second rename or a duplicate root qdisc.
declare -A devices=()
addresses=$(ip -j -4 addr show | jq -r '
    .[] | .ifname as $dev | .addr_info[]? | [$dev, "\(.local)/\(.prefixlen)"] | @tsv')
while IFS=$'\t' read -r dev address; do
    [[ -n "$dev" ]] || continue
    prefix=$(cidr_to_net "$address")
    [[ -n "$prefix" ]] || continue
    devices[$prefix]=$dev
done <<< "$addresses"

# Stage all renames first so two interfaces can safely exchange names.
# Ignore unrelated Docker/CNI interfaces and legacy rows without an address.
declare -a staged=() records=()
while IFS= read -r row || [[ -n "$row" ]]; do
    [[ -n "$row" ]] || continue
    IFS=: read -r name prefix latency bw loss extra <<< "$row"
    dev=${devices[$prefix]-}
    if [[ -z "$dev" ]]; then
        [[ -z "$extra" ]] && continue
        echo "Missing interface for $name ($prefix), cannot apply traffic control" >&2
        exit 1
    fi
    if [[ "$dev" != "$name" ]]; then
        tmp="seedtmp${#staged[@]}"
        ip link set "$dev" down
        ip link set "$dev" name "$tmp"
        dev=$tmp
    fi
    staged+=("$dev")
    records+=("$row")
done < "$ifinfo"
#正式改名并启用网卡
for index in "${!staged[@]}"; do
    name=${records[index]%%:*}
    dev=${staged[index]}
    if [[ "$dev" != "$name" ]]; then ip link set "$dev" name "$name"; fi
    ip link set "$name" up
done

# All interfaces now have their final names.
for row in "${records[@]}"; do
    apply_traffic_control "$row"
done
"""


class Base(Layer, Graphable):
    """!
    @brief The base layer.
    """

    __ases: Dict[int, AutonomousSystem]
    __ixes: Dict[int, InternetExchange]

    __name_servers: List[str]

    def getAvailableOptions(self):
        from seedemu.core.OptionRegistry import OptionRegistry
        opt_keys = [ o.fullname() for o in SysctlOpts().components_recursive()]
        return [OptionRegistry().getOption(o) for o in opt_keys]

    def __init__(self):
        """!
        @brief Base layer constructor.
        """
        super().__init__()
        self.__ases = {}
        self.__ixes = {}
        self.__name_servers = []

    def __setstate__(self, state: dict) -> None:
        """Restore Base references when loading emulators saved without them."""
        self.__dict__.update(state)
        for system in self.__ases.values():
            system._setBase(self, if_missing=True)

    def getName(self) -> str:
        return "Base"
    
    # the base layer is the wrong place for this, since subsequent layers
    # might add further features to ASes
    '''
    def applyFeaturesToNodes(self, _as: AutonomousSystem, emulator: Emulator):
        """!
        """
        #@note 'use_envsubst' is a special feature which can be set, to turn all the variables that are set at AS scope
        #   into runtime variables(the default is false -> hardcoded buildtime only variables ).
        #useenvsubst='use_envsubst' in _as.getFeatures()
        reg = emulator.getRegistry()
        all_nodes = [ obj for (scope,typ,name),obj  in reg.getAll( ) if scope==str(_as.getAsn()) and typ in ['rnode','hnode','csnode','rsnode'] ]

        for k,v in self.getFeatures():
           for node in all_nodes:
                node.setCustomEnv2(k,v,scope=ScopeTier.AS,
                                    use_envsubst=_as.useEnvsubst(k) or node.getCustomEnv('use_envsubst')=='true')
        pass
    '''

    def configure(self, emulator: Emulator):
        
        self._log('registering nodes...')
        for asobj in self.__ases.values():
            if len(asobj.getNameServers()) == 0:
                asobj.setNameServers(self.__name_servers)

            asobj.registerNodes(emulator)
            asobj.inheritOptions(emulator)
            

        self._log('setting up internet exchanges...')
        for ix in self.__ixes.values(): ix.configure(emulator)

        self._log('setting up autonomous systems...')
        for asobj in self.__ases.values(): asobj.configure(emulator)
        super().configure(emulator)

    def render(self, emulator: Emulator) -> None:
        for ((scope, type, name), obj) in emulator.getRegistry().getAll().items():

            if type not in ['rs', 'rnode', 'hnode', 'csnode']:
                continue

            node: Node = obj
            # Routing may append a service network later. TrafficControl.render
            # extends only the rows that have a profile.
            ifinfo = ''
            for iface in node.getInterfaces():
                net = iface.getNet()
                [l, b, d] = iface.getLinkProperties()
                ifinfo += '{}:{}:{}:{}:{}\n'.format(net.getName(), net.getPrefix(), l, b, d)

            node.setFile('/ifinfo.txt', ifinfo)
            node.setFile('/interface_setup', BaseFileTemplates['interface_setup_script'])
            node.insertStartCommand(0, '/interface_setup')
            node.insertStartCommand(0, 'chmod +x /interface_setup')

    def setNameServers(self, servers: List[str]) -> Base:
        """!
        @brief set recursive name servers to use on all nodes. Can be override
        by calling setNameServers at AS level or node level.

        @param servers list of IP addresses of recursive name servers.

        @returns self, for chaining API calls.
        """
        self.__name_servers = servers

        return self

    def getNameServers(self) -> List[str]:
        """!
        @brief get configured recursive name servers for all nodes.

        @returns list of IP addresses of recursive name servers
        """
        return self.__name_servers

    def createAutonomousSystem(self, asn: int) -> AutonomousSystem:
        """!
        @brief Create a new AutonomousSystem.

        @param asn ASN of the new AS.
        @returns created AS.
        @throws AssertionError if asn exists.
        """
        assert asn not in self.__ases, "as{} already exist.".format(asn)
        self.__ases[asn] = AutonomousSystem(asn, base=self)
        return self.__ases[asn]

    def getAutonomousSystem(self, asn: int) -> AutonomousSystem:
        """!
        @brief Create an existing AutonomousSystem.

        @param asn ASN of the AS.
        @returns AS.
        @throws AssertionError if asn does not exist.
        """
        assert asn in self.__ases, "as{} does not exist.".format(asn)
        return self.__ases[asn]

    def setAutonomousSystem(self, asObject: AutonomousSystem):
        """!
        @brief Set AS to an existing AS object.

        @param asObject AS object.
        """
        asn = asObject.getAsn()
        asObject._setBase(self)
        self.__ases[asn] = asObject

    def createInternetExchange(self, asn: int, prefix: str = "auto", aac: AddressAssignmentConstraint = None, create_rs=True, rsAddress = None) -> InternetExchange:
        """!
        @brief Create a new InternetExchange.

        @param asn ASN of the new IX.
        @param prefix (optional) prefix of the IX peering LAN.
        @param aac (optional) Address assignment constraint.
        @param create_rs (optional) create route server node for the IX or not.
        @param rsAddress (optional) specific address for the route server.
        @returns created IX.
        @throws AssertionError if IX exists.
        """
        assert asn not in self.__ixes, "ix{} already exist.".format(asn)
        self.__ixes[asn] = InternetExchange(asn, prefix, aac, create_rs, rsAddress)
        return self.__ixes[asn]

    def getInternetExchange(self, asn: int) -> InternetExchange:
        """!
        @brief Get an existing InternetExchange.

        @param asn ASN of the IX.
        @returns InternetExchange.
        @throws AssertionError if ix does not exist.
        """
        assert asn in self.__ixes, "ix{} does not exist.".format(asn)
        return self.__ixes[asn]

    def setInternetExchange(self, ixObject: InternetExchange):
        """!
        @brief Set IX to an existing IX object.

        @param ixObject IX object.
        """
        asn = ixObject.getId()
        self.__ixes[asn] = ixObject

    def getAsns(self) -> List[int]:
        """!
        @brief Get list of ASNs.

        @returns List of ASNs.
        """
        return list(self.__ases.keys())

    def getInternetExchangeIds(self) -> List[int]:
        """!
        @brief Get list of IX IDs.

        @returns List of IX IDs.
        """
        return list(self.__ixes.keys())

    def getNodesByName(self, name:str) -> List[Node]:
        """!
        @brief Get list of Nodes by name.

        @returns List of Nodes whose name is start with input_name.
        """
        nodes = []
        for _as in self.__ases.values():
            for host_name in _as.getHosts():
                if host_name.startswith(name):
                    nodes.append(_as.getHost(host_name))
        return nodes

    def getNodeByAsnAndName(self, asn:id, name:str) -> Node:
        _as = self.__ases[asn]
        node = _as.getHost(name)
        return node

    def _doCreateGraphs(self, emulator: Emulator):
        graph = self._addGraph('Layer 2 Connections', False)
        for asobj in self.__ases.values():
            asobj.createGraphs(emulator)
            asgraph = asobj.getGraph('AS{}: Layer 2 Connections'.format(asobj.getAsn()))
            graph.copy(asgraph)

    def print(self, indent: int) -> str:
        out = ' ' * indent
        out += 'BaseLayer:\n'

        indent += 4
        out += ' ' * indent
        out += 'AutonomousSystems:\n'
        for _as in self.__ases.values():
            out += _as.print(indent + 4)

        out += ' ' * indent
        out += 'InternetExchanges:\n'
        for _as in self.__ixes.values():
            out += _as.print(indent + 4)

        return out
