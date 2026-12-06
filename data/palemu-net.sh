#!/bin/sh -
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Shared network for palemu instances. Derived from Waydroid's
# waydroid-net.sh (itself derived from LXC's lxc-net), but fully parameterised
# so it never collides with the stock waydroid0 bridge or LXC's lxcbr0:
#   - its own bridge, subnet, dnsmasq instance, pid/lease/hosts files
#   - iptables rules in chains of its own, reached only from its bridge or subnet
#   - an nftables table named "palemu" (never "lxc")
#
# What instances may do:
#   - reach the internet (masqueraded as the host), but no private address: not the home network
#     (router, NAS, printers), not a VPN's or Tailscale's network, not containers on the host
#   - with "Cast to TVs" on (PLM_CAST_DEVICES), reach the Cast devices the daemon found on the home
#     network (PLM_CAST_TVS) on Cast's ports, and ask the daemon's relay for them (mDNS)
#   - ask the host for DHCP and DNS; nothing else on the host
#   - nothing reaches an instance unless it asked (the LAN can't reach its adb port)
#   - with isolation on, instances can't reach each other, on the bridge or through the host
#
# Usage: palemu-net.sh {setup|teardown|refresh|run-dnsmasq|start-dnsmasq|reload|close-firewall|rules}
#   setup           create the bridge and firewall rules
#   teardown        remove firewall rules and the bridge
#   refresh         put back firewall rules a reload of the host's firewall dropped: each chain
#                   replaced in one step, so nothing is let through meanwhile
#   run-dnsmasq     exec dnsmasq in the foreground (for a systemd service)
#   start-dnsmasq   start dnsmasq in the background (no systemd)
#   reload          make a running dnsmasq re-read the static hosts file
#   close-firewall  remove the rules the daemon added to the host's own nftables tables
#   rules {iptables|nft}  print the rules setup and refresh apply
#
# Configuration comes from the environment (normally an EnvironmentFile
# written by the daemon); every variable has a default.

: "${PLM_BRIDGE:=plm0}"
: "${PLM_BRIDGE_MAC:=02:57:44:4d:00:00}"
: "${PLM_ADDR:=192.168.241.1}"
: "${PLM_NETMASK:=255.255.255.0}"
: "${PLM_NETWORK:=192.168.241.0/24}"
: "${PLM_DHCP_START:=192.168.241.0}"
: "${PLM_VARRUN:=/run/palemu}"
: "${PLM_HOSTSFILE:=${PLM_VARRUN}/dhcp-hosts}"
: "${PLM_LEASEFILE:=/var/lib/misc/dnsmasq.${PLM_BRIDGE}.leases}"
: "${PLM_USE_NFT:=false}"
: "${PLM_NFT_TABLE:=palemu}"
: "${PLM_ISOLATE:=true}"
: "${PLM_CAST_DEVICES:=}"      # devices with "Cast to TVs" on (their addresses)
: "${PLM_CAST_TVS:=}"          # the Cast devices the daemon's relay found (palemu/daemon/cast.py)

CH_IN=PLM-INPUT
CH_FWD=PLM-FORWARD
CH_NAT=PLM-POSTROUTING

# Where devices may not go: private addresses (the home network, and the networks of VPNs and
# containers, RFC 1918), carrier-grade NAT (Tailscale), link-local and multicast. The devices' own
# subnet is one of these; traffic between devices is decided before (between_instances).
PRIVATE_NETS="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 169.254.0.0/16 224.0.0.0/4"
# Cast's control connections (the TV's own ports); its streams go by UDP
CAST_TCP_PORTS="8008,8009,8443"
MDNS_GROUP=224.0.0.251

# The host's default iptables, as Docker, ufw and libvirt use: with both backends present, rules in
# the other one can't help, since a DROP in either backend wins (Docker's FORWARD policy on Arch).
IPTABLES_BIN="$(command -v iptables)"
[ -n "$IPTABLES_BIN" ] || IPTABLES_BIN="$(command -v iptables-legacy)"

firewalld_running() {
    command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1
}

use_nft() {
    [ "$PLM_USE_NFT" = "true" ] && command -v nft >/dev/null 2>&1 && nft list ruleset >/dev/null 2>&1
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
    if [ "$PLM_ISOLATE" = "true" ]; then echo DROP; else echo ACCEPT; fi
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

# Our chains, as iptables-restore reads them. With --noflush, a chain named here is created or
# emptied and filled again within its table's COMMIT: one step, never a moment without the rules.
ipt_rules() {
    echo "*filter"
    echo ":$CH_IN - [0:0]"
    echo "-A $CH_IN -p udp --dport 67 -j ACCEPT"
    echo "-A $CH_IN -d $PLM_ADDR -p udp --dport 53 -j ACCEPT"
    echo "-A $CH_IN -d $PLM_ADDR -p tcp --dport 53 -j ACCEPT"
    for dev in $PLM_CAST_DEVICES; do
        echo "-A $CH_IN -s $dev -d $MDNS_GROUP -p udp --dport 5353 -j ACCEPT"
    done
    echo "-A $CH_IN -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"
    echo "-A $CH_IN -j DROP"
    echo ":$CH_FWD - [0:0]"
    echo "-A $CH_FWD -i $PLM_BRIDGE -o $PLM_BRIDGE -j $(between_instances)"
    for dev in $PLM_CAST_DEVICES; do
        for tv in $PLM_CAST_TVS; do
            echo "-A $CH_FWD -i $PLM_BRIDGE -s $dev -d $tv -p tcp -m multiport --dports $CAST_TCP_PORTS -j ACCEPT"
            echo "-A $CH_FWD -i $PLM_BRIDGE -s $dev -d $tv -p udp -j ACCEPT"
        done
    done
    for net in $PRIVATE_NETS; do
        echo "-A $CH_FWD -i $PLM_BRIDGE -d $net -j REJECT"
    done
    echo "-A $CH_FWD -i $PLM_BRIDGE -j ACCEPT"
    echo "-A $CH_FWD -o $PLM_BRIDGE -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT"
    echo "-A $CH_FWD -o $PLM_BRIDGE -j DROP"
    echo "COMMIT"
    echo "*nat"
    echo ":$CH_NAT - [0:0]"
    echo "-A $CH_NAT -s $PLM_NETWORK ! -d $PLM_NETWORK -j MASQUERADE"
    echo "COMMIT"
}

ipt_up() {
    ipt_rules | "${IPTABLES_BIN}-restore" $IPT_LOCK --noflush || return 1
    ensure_jump filter INPUT -i "$PLM_BRIDGE" -j "$CH_IN" || return 1
    ensure_jump filter FORWARD -o "$PLM_BRIDGE" -j "$CH_FWD" || return 1
    ensure_jump filter FORWARD -i "$PLM_BRIDGE" -j "$CH_FWD" || return 1
    ensure_jump nat POSTROUTING -s "$PLM_NETWORK" -j "$CH_NAT" || return 1
}

ipt_down() {
    drop_rule filter INPUT -i "$PLM_BRIDGE" -j "$CH_IN"
    drop_rule filter FORWARD -o "$PLM_BRIDGE" -j "$CH_FWD"
    drop_rule filter FORWARD -i "$PLM_BRIDGE" -j "$CH_FWD"
    drop_rule nat POSTROUTING -s "$PLM_NETWORK" -j "$CH_NAT"
    for tc in "filter $CH_IN" "filter $CH_FWD" "nat $CH_NAT"; do
        set -- $tc
        ipt -t "$1" -F "$2" 2>/dev/null || true
        ipt -t "$1" -X "$2" 2>/dev/null || true
    done
    ipt_old_down
}

ipt_old_down() {
    # Rules earlier versions added straight to the built-in chains
    for proto in udp tcp; do
        for port in 67 53; do
            drop_rule filter INPUT -i "$PLM_BRIDGE" -p "$proto" --dport "$port" -j ACCEPT
        done
    done
    drop_rule filter FORWARD -i "$PLM_BRIDGE" -j ACCEPT
    drop_rule filter FORWARD -o "$PLM_BRIDGE" -j ACCEPT
    drop_rule nat POSTROUTING -s "$PLM_NETWORK" ! -d "$PLM_NETWORK" -j MASQUERADE
    drop_rule mangle POSTROUTING -o "$PLM_BRIDGE" -p udp -m udp --dport 68 -j CHECKSUM --checksum-fill
    return 0
}

# --- nftables -----------------------------------------------------------------------------

# One nft run is one transaction: the tables are emptied and filled again in one step
nft_rules() {
    verdict="$(between_instances | tr 'A-Z' 'a-z')"
    private="$(echo $PRIVATE_NETS | sed 's/ /, /g')"
    cast_in="" cast_fwd=""
    if [ -n "$PLM_CAST_DEVICES" ]; then
        devs="$(echo $PLM_CAST_DEVICES | sed 's/ /, /g')"
        cast_in="add rule inet ${PLM_NFT_TABLE} input iifname ${PLM_BRIDGE} ip saddr { ${devs} } ip daddr ${MDNS_GROUP} udp dport 5353 accept;"
        if [ -n "$PLM_CAST_TVS" ]; then
            tvs="$(echo $PLM_CAST_TVS | sed 's/ /, /g')"
            ports="$(echo $CAST_TCP_PORTS | sed 's/,/, /g')"
            cast_fwd="add rule inet ${PLM_NFT_TABLE} forward iifname ${PLM_BRIDGE} ip saddr { ${devs} } ip daddr { ${tvs} } tcp dport { ${ports} } accept;
add rule inet ${PLM_NFT_TABLE} forward iifname ${PLM_BRIDGE} ip saddr { ${devs} } ip daddr { ${tvs} } meta l4proto udp accept;"
        fi
    fi
    echo "add table inet ${PLM_NFT_TABLE};
flush table inet ${PLM_NFT_TABLE};
add chain inet ${PLM_NFT_TABLE} input { type filter hook input priority 0; };
add rule inet ${PLM_NFT_TABLE} input iifname ${PLM_BRIDGE} udp dport 67 accept;
add rule inet ${PLM_NFT_TABLE} input iifname ${PLM_BRIDGE} ip daddr ${PLM_ADDR} udp dport 53 accept;
add rule inet ${PLM_NFT_TABLE} input iifname ${PLM_BRIDGE} ip daddr ${PLM_ADDR} tcp dport 53 accept;
${cast_in}
add rule inet ${PLM_NFT_TABLE} input iifname ${PLM_BRIDGE} ct state established,related accept;
add rule inet ${PLM_NFT_TABLE} input iifname ${PLM_BRIDGE} drop;
add chain inet ${PLM_NFT_TABLE} forward { type filter hook forward priority 0; };
add rule inet ${PLM_NFT_TABLE} forward iifname ${PLM_BRIDGE} oifname ${PLM_BRIDGE} ${verdict};
${cast_fwd}
add rule inet ${PLM_NFT_TABLE} forward iifname ${PLM_BRIDGE} ip daddr { ${private} } reject;
add rule inet ${PLM_NFT_TABLE} forward iifname ${PLM_BRIDGE} accept;
add rule inet ${PLM_NFT_TABLE} forward oifname ${PLM_BRIDGE} ct state established,related accept;
add rule inet ${PLM_NFT_TABLE} forward oifname ${PLM_BRIDGE} drop;
add table ip ${PLM_NFT_TABLE};
flush table ip ${PLM_NFT_TABLE};
add chain ip ${PLM_NFT_TABLE} postrouting { type nat hook postrouting priority 100; };
add rule ip ${PLM_NFT_TABLE} postrouting ip saddr ${PLM_NETWORK} ip daddr != ${PLM_NETWORK} counter masquerade"
}

nft_setup() {
    nft "$(nft_rules)"
}

nft_teardown() {
    nft "add table inet ${PLM_NFT_TABLE};
delete table inet ${PLM_NFT_TABLE};
add table ip ${PLM_NFT_TABLE};
delete table ip ${PLM_NFT_TABLE};"
}

# The rules the daemon adds to the host's own nftables tables (netconfig.opening_rules) carry this comment
close_firewall() {
    command -v nft >/dev/null 2>&1 || return 0
    nft -a list ruleset 2>/dev/null | awk '
        $1 == "table" { family = $2; table = $3 }
        $1 == "chain" { chain = $2 }
        /comment "palemu" # handle [0-9]+$/ { print family, table, chain, $NF }' |
    while read -r family table chain handle; do
        nft delete rule "$family" "$table" "$chain" handle "$handle"
    done
}

# Our rules, the firewalld zone and the record of which backend holds them. Safe to repeat:
# "refresh" runs it on every instance start, since a reload of the host's firewall (firewalld,
# ufw, Docker restarting) can drop any of it.
firewall_up() {
    if use_nft; then
        nft_setup || return 1
    else
        ipt_old_down
        ipt_up || return 1
    fi
    # firewalld rejects DHCP, DNS and forwarding on interfaces it doesn't know (its default zone):
    # put the bridge in "trusted", as Docker and libvirt put theirs in zones of their own. Our input
    # rules still limit instances to DHCP and DNS on the host. Runtime only, hence "refresh".
    if firewalld_running; then
        firewall-cmd --quiet --zone=trusted --change-interface="$PLM_BRIDGE" ||
            echo "warning: firewalld: can't trust ${PLM_BRIDGE}; instances may get no network" >&2
    fi
    # Where our rules are, for the daemon's check of the host's own firewall (netconfig.firewall_blockers)
    if use_nft; then
        echo nft
    elif "$IPTABLES_BIN" -V 2>/dev/null | grep -q nf_tables; then
        echo iptables-nft
    else
        echo iptables-legacy
    fi > "${PLM_VARRUN}/network_up"
}

# Interfaces of other software that routes through this host and needs ip_forward kept on
other_forwarders() {
    for dev in /sys/class/net/*; do
        case "${dev##*/}" in
            "$PLM_BRIDGE") ;;
            docker*|br-*|virbr*|lxcbr*|lxdbr*|incusbr*|waydroid*|podman*|cni*|flannel*|tailscale*|wg*|tun*|zt*)
                return 0 ;;
        esac
    done
    return 1
}

# --- commands -----------------------------------------------------------------------------

setup() {
    if [ -f "${PLM_VARRUN}/network_up" ]; then
        teardown force
    fi

    FAILED=1
    cleanup() {
        set +e
        if [ "$FAILED" = "1" ]; then
            echo "Failed to set up palemu network" >&2
            teardown force
            exit 1
        fi
    }
    trap cleanup EXIT HUP INT TERM
    set -e

    mkdir -p "$PLM_VARRUN"
    if command -v restorecon >/dev/null 2>&1; then
        restorecon "$PLM_VARRUN" || true
    fi
    [ -f "$PLM_HOSTSFILE" ] || : > "$PLM_HOSTSFILE"

    [ -d "/sys/class/net/${PLM_BRIDGE}" ] || ip link add dev "$PLM_BRIDGE" type bridge
    # Instances only get IPv4. Without IPv6 on the bridge, an instance can't send the host
    # router advertisements and become its IPv6 router.
    echo 1 > "/proc/sys/net/ipv6/conf/${PLM_BRIDGE}/disable_ipv6" 2>/dev/null || true
    if [ "$(cat /proc/sys/net/ipv4/ip_forward)" != 1 ]; then
        : > "${PLM_VARRUN}/ip_forward_set"      # we turned it on: teardown may turn it off again
        echo 1 > /proc/sys/net/ipv4/ip_forward
    fi

    ip addr flush dev "$PLM_BRIDGE"
    ip addr add "${PLM_ADDR}/$(_netmask2cidr "$PLM_NETMASK")" broadcast + dev "$PLM_BRIDGE"
    ip link set dev "$PLM_BRIDGE" address "$PLM_BRIDGE_MAC"
    ip link set dev "$PLM_BRIDGE" up

    firewall_up
    FAILED=0
    trap - EXIT HUP INT TERM
}

teardown() {
    [ -f "${PLM_VARRUN}/network_up" ] || [ "$1" = "force" ] || { echo "palemu network isn't up"; return 0; }
    set +e
    close_firewall
    firewalld_running && firewall-cmd --quiet --zone=trusted --remove-interface="$PLM_BRIDGE" 2>/dev/null
    # Everything we may have added, whichever backend this or an earlier setup used
    command -v nft >/dev/null 2>&1 && nft_teardown 2>/dev/null
    for bin in iptables iptables-legacy; do
        IPTABLES_BIN="$(command -v "$bin")" || continue
        ipt_lock_for
        ipt_down
    done
    if [ -d "/sys/class/net/${PLM_BRIDGE}" ]; then
        ip addr flush dev "$PLM_BRIDGE"
        ip link set dev "$PLM_BRIDGE" down
        # Leave the bridge alone if containers are still attached to it
        ls "/sys/class/net/${PLM_BRIDGE}/brif/"* >/dev/null 2>&1 || ip link delete "$PLM_BRIDGE"
    fi
    if [ -f "${PLM_VARRUN}/ip_forward_set" ]; then
        other_forwarders || echo 0 > /proc/sys/net/ipv4/ip_forward
        rm -f "${PLM_VARRUN}/ip_forward_set"
    fi
    rm -f "${PLM_VARRUN}/network_up"
}

refresh() {
    [ -f "${PLM_VARRUN}/network_up" ] && [ -d "/sys/class/net/${PLM_BRIDGE}" ] || return 0
    firewall_up || { echo "couldn't put palemu's firewall rules back" >&2; exit 1; }
}

run_dnsmasq() {
    for DNSMASQ_USER in lxc-dnsmasq dnsmasq nobody; do
        getent passwd "$DNSMASQ_USER" >/dev/null && break
    done
    mkdir -p "$(dirname "$PLM_LEASEFILE")"
    [ -f "$PLM_HOSTSFILE" ] || : > "$PLM_HOSTSFILE"
    # Static mode: only MACs listed in the hosts file get an address, so every
    # instance always gets the same IP. SIGHUP re-reads the hosts file.
    # --no-hosts: instances resolve internet names, never the host's /etc/hosts entries.
    # --dhcp-ignore-names: an instance can't claim a name (say "wpad") for the others to resolve.
    exec dnsmasq "$@" --conf-file=/dev/null -u "$DNSMASQ_USER" \
        --strict-order --bind-interfaces --pid-file="${PLM_VARRUN}/dnsmasq.pid" \
        --listen-address "$PLM_ADDR" --dhcp-range "${PLM_DHCP_START},static" \
        --dhcp-hostsfile="$PLM_HOSTSFILE" --dhcp-no-override \
        --except-interface=lo --interface="$PLM_BRIDGE" \
        --dhcp-leasefile="$PLM_LEASEFILE" --dhcp-authoritative \
        --no-hosts --dhcp-ignore-names
}

reload() {
    pid=$(cat "${PLM_VARRUN}/dnsmasq.pid" 2>/dev/null) && kill -HUP "$pid"
}

case "$1" in
    setup) setup ;;
    teardown) teardown "$2" ;;
    refresh) refresh ;;
    run-dnsmasq) run_dnsmasq --keep-in-foreground ;;
    start-dnsmasq) run_dnsmasq ;;
    reload) reload ;;
    close-firewall) close_firewall ;;
    rules) if [ "$2" = nft ]; then nft_rules; else ipt_rules; fi ;;
    *)
        echo "Usage: $0 {setup|teardown|refresh|run-dnsmasq|start-dnsmasq|reload|close-firewall|rules}" >&2
        exit 2
        ;;
esac
