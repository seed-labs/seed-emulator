#!/bin/sh
# Run inside the ingress router. Change or display its data-plane route to the target LAN.
set -eu
prefix=198.18.35.0/24
case "${1:-show}" in
  restore) ip route replace "$prefix" nexthop via 198.18.31.20 dev ix31 weight 3 nexthop via 198.18.32.20 dev ix32 weight 1 ;;
  withdraw) ip route replace "$prefix" via 198.18.31.20 dev ix31 ;;
  show) ;;
  *) echo "usage: $0 {restore|withdraw|show}" >&2; exit 2 ;;
esac
ip -j -4 route show exact "$prefix"
