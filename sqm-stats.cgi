#!/bin/sh
# Read-only JSON stats for the Starlink Monitor dashboard.
# Lives at /www/cgi-bin/sqm-stats (served by uhttpd on the LAN only).
WAN=__WAN__
IFB=ifb4$WAN

echo "Content-Type: application/json"
echo "Access-Control-Allow-Origin: *"
echo ""

bw()    { tc qdisc show dev "$1" 2>/dev/null | grep -o 'bandwidth [0-9.]*[KMG]\{0,1\}bit' | head -n1 | awk '{print $2}'; }
drops() { d="$(tc -s qdisc show dev "$1" 2>/dev/null | grep -o 'dropped [0-9]*' | head -n1 | awk '{print $2}')"; echo "${d:-0}"; }
bytes() { cat "/sys/class/net/$1/statistics/$2" 2>/dev/null || echo 0; }

AR="stopped"
pgrep -f cake-autorate >/dev/null 2>&1 && AR="running"
SPEED="$(cat /sys/class/net/$WAN/speed 2>/dev/null || echo 0)"
LOAD="$(cut -d' ' -f1 /proc/loadavg)"
TEMP="$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo 0)"

printf '{"wan":"%s","dl_rate":"%s","ul_rate":"%s","dl_drops":%s,"ul_drops":%s,' \
  "$WAN" "$(bw "$IFB")" "$(bw "$WAN")" "$(drops "$IFB")" "$(drops "$WAN")"
printf '"rx_bytes":%s,"tx_bytes":%s,"link_mbps":%s,"autorate":"%s","load1":%s,"cpu_temp_c":%s}\n' \
  "$(bytes "$WAN" rx_bytes)" "$(bytes "$WAN" tx_bytes)" "${SPEED:-0}" "$AR" "${LOAD:-0}" "$((TEMP/1000))"
