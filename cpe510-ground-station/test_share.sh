#!/bin/bash
# Check share.nft in throwaway network namespaces. Real interfaces are untouched. Run with sudo.
set -eu
rules=$(dirname -- "$(readlink -f -- "$0")")/share.nft
clean() { for n in cl rt up; do ip netns del "cpetest-$n" 2>/dev/null || true; done; }
trap clean EXIT; clean
for n in cl rt up; do ip netns add "cpetest-$n"; ip -n "cpetest-$n" link set lo up; done
ip link add eth0 netns cpetest-rt type veth peer name c0 netns cpetest-cl
ip link add wlan0 netns cpetest-rt type veth peer name u0 netns cpetest-up
R="ip -n cpetest-rt"; C="ip -n cpetest-cl"; U="ip -n cpetest-up"
$R addr add 192.168.0.10/24 dev eth0; $R addr add 172.20.5.2/24 dev wlan0; $R link set eth0 up; $R link set wlan0 up
$C addr add 192.168.0.100/24 dev c0; $C link set c0 up; $C route add default via 192.168.0.10
$U addr add 172.20.5.1/24 dev u0; $U addr add 1.1.1.1/32 dev u0; $U link set u0 up
$R route add default via 172.20.5.1
ip netns exec cpetest-rt sysctl -q -w net.ipv4.ip_forward=1
ip netns exec cpetest-rt nft -f "$rules"
ip netns exec cpetest-rt nft -f "$rules"   # reloading must also work
fail=0
check() { # name expected namespace address
    if ip netns exec "cpetest-$3" ping -n -c1 -W1 "$4" >/dev/null 2>&1; then got=yes; else got=no; fi
    [ "$got" = "$2" ] && echo "ok   $1" || { echo "FAIL $1"; fail=1; }
}
check "client reaches the internet" yes cl 1.1.1.1
check "client reaches the Pi" yes cl 192.168.0.10
check "client cannot reach devices on the upstream Wi-Fi" no cl 172.20.5.1
check "Pi itself still reaches the upstream Wi-Fi" yes rt 172.20.5.1
$U route add 192.168.0.0/24 via 172.20.5.2
check "upstream Wi-Fi cannot reach the CPE's network" no up 192.168.0.100
exit $fail
