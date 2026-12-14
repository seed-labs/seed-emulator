#!/bin/sh
# Inside one dedicated target Pod, create or control two routed veth branches and
# a receiver netns. RR_INTERFACE/RR_ADDRESS/RR_GATEWAY identify the attached RR
# ring. TARGET_VIP/BRANCH_A/BRANCH_B are three unused IPs from that ring.
# The Pod's ring address must be configured first. Install routes to the source
# hosts through RR_GATEWAY separately. The status command prints JSON evidence.
set -eu
: "${RR_INTERFACE:?}" "${RR_ADDRESS:?}" "${RR_GATEWAY:?}" "${TARGET_VIP:?}" "${BRANCH_A:?}" "${BRANCH_B:?}"
state=/run/baywatch-target-weights
muted=/run/baywatch-target-muted

# Configure an isolated node namespace, including ICMP replies to probe traffic.
configureNode() {
    ns=$1
    ip -n "$ns" link set lo up
    ip netns exec "$ns" sh -ec '
        sysctl -qw net.ipv4.ip_forward=1 net.ipv4.icmp_ratelimit=0
        for dir in /proc/sys/net/ipv4/conf/*; do
            echo 0 > "$dir/rp_filter"
            echo 0 > "$dir/send_redirects"
        done'
}

# $1=branch netns, $2=unique veth stem, $3=branch ICMP source IP, $4-$7
# are the private host/branch and branch/receiver link addresses.
connectBranch() {
    ns=$1; stem=$2; response=$3; ingresso=$4; upstream=$5; down=$6; receiver=$7
    ip link add "$stem" type veth peer name uplink netns "$ns"
    ip address add "$ingresso/30" dev "$stem"
    ip link set "$stem" up
    ip -n "$ns" address add "$upstream/30" dev uplink
    ip -n "$ns" link set dev uplink up
    ip -n "$ns" link add name egress type veth peer name "$stem" netns bwtarget
    ip -n "$ns" address add "$down/30" dev egress
    ip -n "$ns" link set dev egress up
    ip -n bwtarget address add "$receiver/30" dev "$stem"
    ip -n bwtarget link set "$stem" up
    ip -n "$ns" address add "$response/32" dev lo
    ip -n "$ns" route replace "$TARGET_VIP/32" via "$receiver" dev egress
    ip -n "$ns" route replace default via "$ingresso" dev uplink src "$response"
}

# $1 and $2 are kernel nexthop weights, each an integer from 1 to 256.
installWeights() {
    a=$1; b=$2
    case "$a:$b" in *[!0-9:]*|:*|*:) echo 'weights require two integers' >&2; exit 2;; esac
    [ "$a" -ge 1 ] && [ "$a" -le 256 ] && [ "$b" -ge 1 ] && [ "$b" -le 256 ] || exit 2
    enableReplies
    ip link set bwa up
    ip link set bwb up
    ip route replace "$BRANCH_A/32" via 198.19.254.2 dev bwa
    ip route replace "$BRANCH_B/32" via 198.19.254.6 dev bwb
    ip -n bwmajor route replace default via 198.19.254.1 dev uplink src "$BRANCH_A"
    ip -n bwminor route replace default via 198.19.254.5 dev uplink src "$BRANCH_B"
    ip -n bwmajor route replace "$TARGET_VIP/32" via 198.19.254.10 dev egress
    ip -n bwminor route replace "$TARGET_VIP/32" via 198.19.254.14 dev egress
    ip -n bwtarget route replace default via 198.19.254.9 dev bwa src "$TARGET_VIP"
    ip route replace "$TARGET_VIP/32" nexthop via 198.19.254.2 dev bwa weight "$a" \
        nexthop via 198.19.254.6 dev bwb weight "$b"
    printf '%s %s\n' "$a" "$b" > "$state"
}

# Use a local-OUTPUT ICMP-only filter in the minor namespace. Transit packets
# keep forwarding, including UDP probes that the receiver answers at higher TTL.
suppressReplies() {
    [ ! -e "$muted" ] || return 0
    if command -v iptables >/dev/null && ip netns exec bwminor iptables -I OUTPUT \
            -p icmp --icmp-type 11/0 -j DROP; then
        echo iptables > "$muted"
    else
        ip netns exec bwminor tc qdisc replace dev uplink clsact
        ip netns exec bwminor tc filter replace dev uplink egress protocol ip pref 120 flower \
            src_ip "$BRANCH_B/32" ip_proto icmp type 11 code 0 action drop
        echo tc > "$muted"
    fi
}

# Remove only the rule owned by silent mode in the target's private namespace.
enableReplies() {
    if [ -e "$muted" ]; then
        if [ "$(cat "$muted")" = iptables ]; then
            ip netns exec bwminor iptables -D OUTPUT -p icmp --icmp-type 11/0 -j DROP
        else
            ip netns exec bwminor tc filter del dev uplink egress protocol ip pref 120
        fi
        rm "$muted"
    fi
}

case "${1-}" in
init)
    ip -4 -o address show dev "$RR_INTERFACE" | awk -v ip="$RR_ADDRESS" '
        {split($4,fields,"/"); if(fields[1]==ip) found=1} END {exit !found}'
    # Each file belongs to this Pod. Clean up an interrupted first-time init
    # before creating the topology. A retry after successful init keeps its state.
    if [ -f "$state" ]; then exit 0; fi
    for ns in bwmajor bwminor bwtarget; do
        if ip netns list | awk '{print $1}' | grep -qx "$ns"; then ip netns del "$ns"; fi
        ip netns add "$ns"
    done
    connectBranch bwmajor bwa "$BRANCH_A" 198.19.254.1 198.19.254.2 198.19.254.9 198.19.254.10
    connectBranch bwminor bwb "$BRANCH_B" 198.19.254.5 198.19.254.6 198.19.254.13 198.19.254.14
    for ns in bwmajor bwminor bwtarget; do configureNode "$ns"; done
    ip -n bwtarget address add "$TARGET_VIP/32" dev lo
    ip -n bwtarget route replace default via 198.19.254.9 dev bwa src "$TARGET_VIP"
    sysctl -qw net.ipv4.ip_forward=1 net.ipv4.fib_multipath_hash_policy=3 net.ipv4.fib_multipath_hash_fields=55 net.ipv4.icmp_ratelimit=0
    for dir in /proc/sys/net/ipv4/conf/*; do
        echo 0 > "$dir/rp_filter"
        echo 0 > "$dir/send_redirects"
    done
    # Limit ARP proxying to study addresses. Per-entry proxying succeeds when
    # the replying host route points off the incoming RR interface.
    echo 0 > "/proc/sys/net/ipv4/conf/$RR_INTERFACE/proxy_arp"
    for ip in "$TARGET_VIP" "$BRANCH_A" "$BRANCH_B"; do
        ip neigh replace proxy "$ip" dev "$RR_INTERFACE"
    done
    ip route replace "$BRANCH_A/32" via 198.19.254.2 dev bwa
    ip route replace "$BRANCH_B/32" via 198.19.254.6 dev bwb
    installWeights 3 1
    ;;
equal) installWeights 1 1;;
three) installWeights 3 1;;
skew) installWeights 15 1;;
weights) installWeights "${2:?major weight}" "${3:?minor weight}";;
silent)
    read -r a b < "$state"
    installWeights "$a" "$b"
    suppressReplies
    ;;
down)
    enableReplies
    ip route replace unreachable "$TARGET_VIP/32"
    ip link set bwa down
    ip link set bwb down
    ;;
withdraw|cut)
    enableReplies
    ip link set bwa up
    ip route replace "$TARGET_VIP/32" via 198.19.254.2 dev bwa
    ip link set bwb down
    ;;
restore)
    read -r a b < "$state"
    installWeights "$a" "$b"
    ;;
status|show)
    python3 - "$TARGET_VIP" "$RR_INTERFACE" <<'PY'
import json
import os
import subprocess
import sys
def query(*args):
    return json.loads(subprocess.check_output(["ip", "-j", *args]))
print(json.dumps({
    "route": query("route", "show", "exact", sys.argv[1] + "/32"),
    "major_link": query("link", "show", "bwa"),
    "minor_link": query("link", "show", "bwb"),
    "minor_icmp_suppression": os.path.exists("/run/baywatch-target-muted"),
    "proxies": query("neigh", "show", "proxy", "dev", sys.argv[2]),
}))
PY
    ;;
*) echo 'usage: controlTarget.sh init|equal|three|skew|weights A B|cut|silent|down|restore|show' >&2; exit 2;;
esac
