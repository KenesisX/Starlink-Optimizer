#!/bin/sh
# Quick health check for the Starlink OpenWrt router. Run: sh /root/router-diag.sh
WAN="$(uci -q get network.wan.device || echo eth1)"
IFB="ifb4$WAN"
ok()  { printf '  \033[32m✔\033[0m %s\n' "$*"; }
bad() { printf '  \033[31m✘\033[0m %s\n' "$*"; }
hdr() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }

hdr "WAN ($WAN)"
SPEED="$(cat /sys/class/net/$WAN/speed 2>/dev/null)"
if [ "${SPEED:-0}" -ge 1000 ]; then ok "Link speed ${SPEED} Mbps"
elif [ -n "$SPEED" ]; then bad "Link speed only ${SPEED} Mbps — bad cable, USB 2 port, or slow adapter. Use a blue USB 3 port + Cat6."
else bad "$WAN is down"; fi
IP4="$(ip -4 addr show "$WAN" | awk '/inet /{print $2}')"
[ -n "$IP4" ] && ok "IPv4 $IP4 (100.64.x.x = normal Starlink CGNAT)" || bad "No IPv4 from Starlink — is bypass mode on?"
ip -6 addr show "$WAN" | grep -q 'inet6 2' && ok "IPv6 global address present" || echo "  · No global IPv6 (optional)"

hdr "Dish reachability"
ping -c2 -W2 192.168.100.1 >/dev/null 2>&1 && ok "Dish 192.168.100.1 answers" || bad "Dish 192.168.100.1 not reachable"
ping -c3 -W2 1.1.1.1 >/tmp/p 2>&1 && ok "Internet: $(tail -1 /tmp/p)" || bad "No internet"

hdr "SQM / CAKE"
if tc qdisc show dev "$WAN" | grep -q cake; then ok "Upload CAKE on $WAN: $(tc qdisc show dev "$WAN" | grep -o 'bandwidth [^ ]*')"; else bad "No CAKE on $WAN — /etc/init.d/sqm restart"; fi
if tc qdisc show dev "$IFB" 2>/dev/null | grep -q cake; then ok "Download CAKE on $IFB: $(tc qdisc show dev "$IFB" | grep -o 'bandwidth [^ ]*')"; else bad "No CAKE on $IFB"; fi
pgrep -f cake-autorate >/dev/null && ok "cake-autorate running" || bad "cake-autorate not running — /etc/init.d/cake-autorate start"
[ "$(uci -q get firewall.@defaults[0].flow_offloading)" = "1" ] && bad "Flow offloading ON (bypasses SQM) — turn off" || ok "Flow offloading off"

hdr "Router health"
echo "  Load: $(cat /proc/loadavg | cut -d' ' -f1-3)   CPU temp: $(( $(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo 0) / 1000 ))°C"
echo "  If load is near 4.0 during speed tests, the Pi CPU is the bottleneck."
[ "$(uci -q get network.globals.packet_steering)" = "1" ] && ok "Packet steering on" || bad "Packet steering off"

hdr "DNS"
nslookup starlink.com 127.0.0.1 >/dev/null 2>&1 && ok "DNS resolving" || bad "DNS failing"

hdr "cake-autorate log (last 5 lines)"
LOG="$(ls -t /var/log/cake-autorate*.log 2>/dev/null | head -n1)"
[ -n "$LOG" ] && tail -n5 "$LOG" | cut -c1-160 || echo "  (no log yet)"
echo
