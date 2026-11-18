#!/bin/sh -
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Shared network for waydroid-manager instances. Derived from Waydroid's
# waydroid-net.sh (itself derived from LXC's lxc-net), but fully parameterised
# so it never collides with the stock waydroid0 bridge or LXC's lxcbr0:
#   - its own bridge, subnet, dnsmasq instance, pid/lease/hosts files
#   - iptables rules in chains of its own, reached only from its bridge or subnet
#   - an nftables table named "waydroid_manager" (never "lxc")
#
# What instances may do:
#   - reach the internet and the LAN (masqueraded as the host)
#   - ask the host for DHCP and DNS; nothing else on the host
#   - nothing reaches an instance unless it asked (the LAN can't reach its adb port)
#   - with isolation on, instances can't reach each other, on the bridge or through the host
#
# Usage: waydroid-manager-net.sh {setup|teardown|refresh|run-dnsmasq|start-dnsmasq|reload|close-firewall}
#   setup           create the bridge and firewall rules
#   teardown        remove firewall rules and the bridge
#   refresh         put back firewall rules a reload of the host's firewall dropped
#   run-dnsmasq     exec dnsmasq in the foreground (for a systemd service)
#   start-dnsmasq   start dnsmasq in the background (no systemd)
#   reload          make a running dnsmasq re-read the static hosts file
#   close-firewall  remove the rules the daemon added to the host's own nftables tables
#
# Configuration comes from the environment (normally an EnvironmentFile
# written by the daemon); every variable has a default.

: "${WDM_BRIDGE:=wdm0}"
: "${WDM_BRIDGE_MAC:=02:57:44:4d:00:00}"
: "${WDM_ADDR:=192.168.241.1}"
: "${WDM_NETMASK:=255.255.255.0}"
: "${WDM_NETWORK:=192.168.241.0/24}"
: "${WDM_DHCP_START:=192.168.241.0}"
: "${WDM_VARRUN:=/run/waydroid-manager}"
: "${WDM_HOSTSFILE:=${WDM_VARRUN}/dhcp-hosts}"
: "${WDM_LEASEFILE:=/var/lib/misc/dnsmasq.${WDM_BRIDGE}.leases}"
: "${WDM_USE_NFT:=false}"
: "${WDM_NFT_TABLE:=waydroid_manager}"
: "${WDM_ISOLATE:=true}"

CH_IN=WDM-INPUT
CH_FWD=WDM-FORWARD
CH_NAT=WDM-POSTROUTING

# The host's default iptables, as Docker, ufw and libvirt use: with both backends present, rules in
# the other one can't help, since a DROP in either backend wins (Docker's FORWARD policy on Arch).
IPTABLES_BIN="$(command -v iptables)"
[ -n "$IPTABLES_BIN" ] || IPTABLES_BIN="$(command -v iptables-legacy)"

firewalld_running() {
    command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1
}

use_nft() {
    [ "$WDM_USE_NFT" = "true" ] && command -v nft >/dev/null 2>&1 && nft list ruleset >/dev/null 2>&1
}

ipt() {
    "$IPTABLES_BIN" $IPT_LOCK "$@"
}

ipt_lock_for() {
    IPT_LOCK="-w"
    "$IPTABLES_BIN" -w -L -n >/dev/null 2>&1 || IPT_LOCK=""
}

if ! use_nft && [ -n "$IPTABLES_BIN" ]; then
    ipt_lock_for
fi

_netmask2cidr() {
    # Assumes there's no "255." after a non-255 byte in the mask
    local x=${1##*255.}
    set -- 0^^^128^192^224^240^248^252^254^ $(( (${#1} - ${#x})*2 )) ${x%%.*}
    x=${1%%$3*}
    echo $(( $2 + (${#x}/4) ))
}

between_instances() {
    if [ "$WDM_ISOLATE" = "true" ]; then echo DROP; else echo ACCEPT; fi
}

# --- iptables -----------------------------------------------------------------------------
# Our rules sit in chains of our own, reached by jumps that only match our bridge or subnet, so
# teardown can remove all of it from any state, even after a setup that failed halfway.

# Add a jump unless it's there: ensure_jump TABLE CHAIN MATCH... -j TARGET
ensure_jump() {
    tbl="$1" chain="$2"
    shift 2
    ipt -t "$tbl" -C "$chain" "$@" 2>/dev/null || ipt -t "$tbl" -I "$chain" 1 "$@"
}

# Remove every copy of a rule: drop_rule TABLE CHAIN RULE...
drop_rule() {
    tbl="$1" chain="$2"
    shift 2
    while ipt -t "$tbl" -D "$chain" "$@" 2>/dev/null; do :; done
}

new_chain() {
    ipt -t "$1" -N "$2" 2>/dev/null || ipt -t "$1" -F "$2"
}

ipt_up() {
    new_chain filter "$CH_IN"
    ipt -A "$CH_IN" -p udp --dport 67 -j ACCEPT
    ipt -A "$CH_IN" -p udp --dport 53 -j ACCEPT
    ipt -A "$CH_IN" -p tcp --dport 53 -j ACCEPT
    ipt -A "$CH_IN" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    ipt -A "$CH_IN" -j DROP

    new_chain filter "$CH_FWD"
    ipt -A "$CH_FWD" -i "$WDM_BRIDGE" -o "$WDM_BRIDGE" -j "$(between_instances)"
    ipt -A "$CH_FWD" -i "$WDM_BRIDGE" -j ACCEPT
    ipt -A "$CH_FWD" -o "$WDM_BRIDGE" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    ipt -A "$CH_FWD" -o "$WDM_BRIDGE" -j DROP

    new_chain nat "$CH_NAT"
    ipt -t nat -A "$CH_NAT" -s "$WDM_NETWORK" ! -d "$WDM_NETWORK" -j MASQUERADE

    ensure_jump filter INPUT -i "$WDM_BRIDGE" -j "$CH_IN"
    ensure_jump filter FORWARD -o "$WDM_BRIDGE" -j "$CH_FWD"
    ensure_jump filter FORWARD -i "$WDM_BRIDGE" -j "$CH_FWD"
    ensure_jump nat POSTROUTING -s "$WDM_NETWORK" -j "$CH_NAT"
}

ipt_down() {
    drop_rule filter INPUT -i "$WDM_BRIDGE" -j "$CH_IN"
    drop_rule filter FORWARD -o "$WDM_BRIDGE" -j "$CH_FWD"
    drop_rule filter FORWARD -i "$WDM_BRIDGE" -j "$CH_FWD"
    drop_rule nat POSTROUTING -s "$WDM_NETWORK" -j "$CH_NAT"
    for tc in "filter $CH_IN" "filter $CH_FWD" "nat $CH_NAT"; do
        set -- $tc
        ipt -t "$1" -F "$2" 2>/dev/null || true
        ipt -t "$1" -X "$2" 2>/dev/null || true
    done
    # Rules earlier versions added straight to the built-in chains
    for proto in udp tcp; do
        for port in 67 53; do
            drop_rule filter INPUT -i "$WDM_BRIDGE" -p "$proto" --dport "$port" -j ACCEPT
        done
    done
    drop_rule filter FORWARD -i "$WDM_BRIDGE" -j ACCEPT
    drop_rule filter FORWARD -o "$WDM_BRIDGE" -j ACCEPT
    drop_rule nat POSTROUTING -s "$WDM_NETWORK" ! -d "$WDM_NETWORK" -j MASQUERADE
    drop_rule mangle POSTROUTING -o "$WDM_BRIDGE" -p udp -m udp --dport 68 -j CHECKSUM --checksum-fill
    return 0
}

# --- nftables -----------------------------------------------------------------------------

nft_setup() {
    verdict="$(between_instances | tr 'A-Z' 'a-z')"
    nft "add table inet ${WDM_NFT_TABLE};
flush table inet ${WDM_NFT_TABLE};
add chain inet ${WDM_NFT_TABLE} input { type filter hook input priority 0; };
add rule inet ${WDM_NFT_TABLE} input iifname ${WDM_BRIDGE} udp dport { 53, 67 } accept;
add rule inet ${WDM_NFT_TABLE} input iifname ${WDM_BRIDGE} tcp dport 53 accept;
add rule inet ${WDM_NFT_TABLE} input iifname ${WDM_BRIDGE} ct state established,related accept;
add rule inet ${WDM_NFT_TABLE} input iifname ${WDM_BRIDGE} drop;
add chain inet ${WDM_NFT_TABLE} forward { type filter hook forward priority 0; };
add rule inet ${WDM_NFT_TABLE} forward iifname ${WDM_BRIDGE} oifname ${WDM_BRIDGE} ${verdict};
add rule inet ${WDM_NFT_TABLE} forward iifname ${WDM_BRIDGE} accept;
add rule inet ${WDM_NFT_TABLE} forward oifname ${WDM_BRIDGE} ct state established,related accept;
add rule inet ${WDM_NFT_TABLE} forward oifname ${WDM_BRIDGE} drop;
add table ip ${WDM_NFT_TABLE};
flush table ip ${WDM_NFT_TABLE};
add chain ip ${WDM_NFT_TABLE} postrouting { type nat hook postrouting priority 100; };
add rule ip ${WDM_NFT_TABLE} postrouting ip saddr ${WDM_NETWORK} ip daddr != ${WDM_NETWORK} counter masquerade"
}

nft_teardown() {
    nft "add table inet ${WDM_NFT_TABLE};
delete table inet ${WDM_NFT_TABLE};
add table ip ${WDM_NFT_TABLE};
delete table ip ${WDM_NFT_TABLE};"
}

# The rules the daemon adds to the host's own nftables tables (netconfig.opening_rules) carry this comment
close_firewall() {
    command -v nft >/dev/null 2>&1 || return 0
    nft -a list ruleset 2>/dev/null | awk '
        $1 == "table" { family = $2; table = $3 }
        $1 == "chain" { chain = $2 }
        /comment "waydroid-manager" # handle [0-9]+$/ { print family, table, chain, $NF }' |
    while read -r family table chain handle; do
        nft delete rule "$family" "$table" "$chain" handle "$handle"
    done
}

# Our rules, the firewalld zone and the record of which backend holds them. Safe to repeat:
# "refresh" runs it on every instance start, since a reload of the host's firewall (firewalld,
# ufw, Docker restarting) can drop any of it.
firewall_up() {
    if use_nft; then
        nft_setup
    else
        ipt_down
        ipt_up
    fi
    # firewalld rejects DHCP, DNS and forwarding on interfaces it doesn't know (its default zone):
    # put the bridge in "trusted", as Docker and libvirt put theirs in zones of their own. Our input
    # rules still limit instances to DHCP and DNS on the host. Runtime only, hence "refresh".
    if firewalld_running; then
        firewall-cmd --quiet --zone=trusted --change-interface="$WDM_BRIDGE" ||
            echo "warning: firewalld: can't trust ${WDM_BRIDGE}; instances may get no network" >&2
    fi
    # Where our rules are, for the daemon's check of the host's own firewall (netconfig.firewall_blockers)
    if use_nft; then
        echo nft
    elif "$IPTABLES_BIN" -V 2>/dev/null | grep -q nf_tables; then
        echo iptables-nft
    else
        echo iptables-legacy
    fi > "${WDM_VARRUN}/network_up"
}

# Interfaces of other software that routes through this host and needs ip_forward kept on
other_forwarders() {
    for dev in /sys/class/net/*; do
        case "${dev##*/}" in
            "$WDM_BRIDGE") ;;
            docker*|br-*|virbr*|lxcbr*|lxdbr*|incusbr*|waydroid*|podman*|cni*|flannel*|tailscale*|wg*|tun*|zt*)
                return 0 ;;
        esac
    done
    return 1
}

# --- commands -----------------------------------------------------------------------------

setup() {
    if [ -f "${WDM_VARRUN}/network_up" ]; then
        teardown force
    fi

    FAILED=1
    cleanup() {
        set +e
        if [ "$FAILED" = "1" ]; then
            echo "Failed to set up waydroid-manager network" >&2
            teardown force
            exit 1
        fi
    }
    trap cleanup EXIT HUP INT TERM
    set -e

    mkdir -p "$WDM_VARRUN"
    if command -v restorecon >/dev/null 2>&1; then
        restorecon "$WDM_VARRUN" || true
    fi
    [ -f "$WDM_HOSTSFILE" ] || : > "$WDM_HOSTSFILE"

    [ -d "/sys/class/net/${WDM_BRIDGE}" ] || ip link add dev "$WDM_BRIDGE" type bridge
    # Instances only get IPv4. Without IPv6 on the bridge, an instance can't send the host
    # router advertisements and become its IPv6 router.
    echo 1 > "/proc/sys/net/ipv6/conf/${WDM_BRIDGE}/disable_ipv6" 2>/dev/null || true
    if [ "$(cat /proc/sys/net/ipv4/ip_forward)" != 1 ]; then
        : > "${WDM_VARRUN}/ip_forward_set"      # we turned it on: teardown may turn it off again
        echo 1 > /proc/sys/net/ipv4/ip_forward
    fi

    ip addr flush dev "$WDM_BRIDGE"
    ip addr add "${WDM_ADDR}/$(_netmask2cidr "$WDM_NETMASK")" broadcast + dev "$WDM_BRIDGE"
    ip link set dev "$WDM_BRIDGE" address "$WDM_BRIDGE_MAC"
    ip link set dev "$WDM_BRIDGE" up

    firewall_up
    FAILED=0
    trap - EXIT HUP INT TERM
}

teardown() {
    [ -f "${WDM_VARRUN}/network_up" ] || [ "$1" = "force" ] || { echo "waydroid-manager network isn't up"; return 0; }
    set +e
    close_firewall
    firewalld_running && firewall-cmd --quiet --zone=trusted --remove-interface="$WDM_BRIDGE" 2>/dev/null
    # Everything we may have added, whichever backend this or an earlier setup used
    command -v nft >/dev/null 2>&1 && nft_teardown 2>/dev/null
    for bin in iptables iptables-legacy; do
        IPTABLES_BIN="$(command -v "$bin")" || continue
        ipt_lock_for
        ipt_down
    done
    if [ -d "/sys/class/net/${WDM_BRIDGE}" ]; then
        ip addr flush dev "$WDM_BRIDGE"
        ip link set dev "$WDM_BRIDGE" down
        # Leave the bridge alone if containers are still attached to it
        ls "/sys/class/net/${WDM_BRIDGE}/brif/"* >/dev/null 2>&1 || ip link delete "$WDM_BRIDGE"
    fi
    if [ -f "${WDM_VARRUN}/ip_forward_set" ]; then
        other_forwarders || echo 0 > /proc/sys/net/ipv4/ip_forward
        rm -f "${WDM_VARRUN}/ip_forward_set"
    fi
    rm -f "${WDM_VARRUN}/network_up"
}

refresh() {
    [ -f "${WDM_VARRUN}/network_up" ] && [ -d "/sys/class/net/${WDM_BRIDGE}" ] || return 0
    firewall_up
}

run_dnsmasq() {
    for DNSMASQ_USER in lxc-dnsmasq dnsmasq nobody; do
        getent passwd "$DNSMASQ_USER" >/dev/null && break
    done
    mkdir -p "$(dirname "$WDM_LEASEFILE")"
    [ -f "$WDM_HOSTSFILE" ] || : > "$WDM_HOSTSFILE"
    # Static mode: only MACs listed in the hosts file get an address, so every
    # instance always gets the same IP. SIGHUP re-reads the hosts file.
    # --no-hosts: instances resolve internet names, never the host's /etc/hosts entries.
    # --dhcp-ignore-names: an instance can't claim a name (say "wpad") for the others to resolve.
    exec dnsmasq "$@" --conf-file=/dev/null -u "$DNSMASQ_USER" \
        --strict-order --bind-interfaces --pid-file="${WDM_VARRUN}/dnsmasq.pid" \
        --listen-address "$WDM_ADDR" --dhcp-range "${WDM_DHCP_START},static" \
        --dhcp-hostsfile="$WDM_HOSTSFILE" --dhcp-no-override \
        --except-interface=lo --interface="$WDM_BRIDGE" \
        --dhcp-leasefile="$WDM_LEASEFILE" --dhcp-authoritative \
        --no-hosts --dhcp-ignore-names
}

reload() {
    pid=$(cat "${WDM_VARRUN}/dnsmasq.pid" 2>/dev/null) && kill -HUP "$pid"
}

case "$1" in
    setup) setup ;;
    teardown) teardown "$2" ;;
    refresh) refresh ;;
    run-dnsmasq) run_dnsmasq --keep-in-foreground ;;
    start-dnsmasq) run_dnsmasq ;;
    reload) reload ;;
    close-firewall) close_firewall ;;
    *)
        echo "Usage: $0 {setup|teardown|refresh|run-dnsmasq|start-dnsmasq|reload|close-firewall}" >&2
        exit 2
        ;;
esac
