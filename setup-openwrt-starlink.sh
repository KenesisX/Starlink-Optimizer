#!/bin/sh
# =============================================================================
#  Strikeback Starlink Router Setup — OpenWrt on Raspberry Pi 4 / 5
#  - WAN on a USB 3 gigabit adapter, LAN on the Pi's built-in port
#  - SQM with CAKE + cake-autorate (live shaping for Starlink's changing speed)
#  - Fast DNS, packet steering, flow offloading off (it breaks SQM)
#  - Read-only JSON stats endpoint for the Starlink Monitor dashboard
#
#  Run ON THE PI after flashing OpenWrt and plugging in the USB adapter:
#     scp setup-openwrt-starlink.sh cake-autorate-starlink.conf.sh sqm-stats.cgi router-diag.sh root@192.168.1.1:/root/
#     ssh root@192.168.1.1 'sh /root/setup-openwrt-starlink.sh'
#
#  Override anything with environment variables, e.g.:
#     DL_MAX_MBPS=300 UL_MAX_MBPS=40 sh setup-openwrt-starlink.sh
# =============================================================================
set -eu

WAN_DEV="${WAN_DEV:-eth1}"          # USB adapter (Starlink side)
LAN_IP="${LAN_IP:-192.168.1.1}"
DNS1="${DNS1:-1.1.1.1}"
DNS2="${DNS2:-9.9.9.9}"
DNS6_1="${DNS6_1:-2606:4700:4700::1111}"
DNS6_2="${DNS6_2:-2620:fe::fe}"
# Shaper limits in Mbps. Set MAX a little ABOVE the best speed you ever see.
DL_MIN_MBPS="${DL_MIN_MBPS:-10}"
DL_BASE_MBPS="${DL_BASE_MBPS:-80}"
DL_MAX_MBPS="${DL_MAX_MBPS:-250}"
UL_MIN_MBPS="${UL_MIN_MBPS:-3}"
UL_BASE_MBPS="${UL_BASE_MBPS:-15}"
UL_MAX_MBPS="${UL_MAX_MBPS:-35}"
INSTALL_DOH="${INSTALL_DOH:-1}"      # 1 = encrypted DNS via https-dns-proxy
HERE="$(cd "$(dirname "$0")" && pwd)"

say()  { printf '\033[1;36m[starlink]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }

[ -f /etc/openwrt_release ] || { echo "This must run on OpenWrt."; exit 1; }
. /etc/openwrt_release
say "OpenWrt ${DISTRIB_RELEASE:-?} on ${DISTRIB_TARGET:-?}"

# --- package manager (OpenWrt 25.x uses apk, older uses opkg) ----------------
if command -v apk >/dev/null 2>&1; then
  PKG_UPDATE="apk update"; PKG_ADD="apk add"
else
  PKG_UPDATE="opkg update"; PKG_ADD="opkg install"
fi

say "Checking internet (needed to download packages)..."
if ! ping -c1 -W3 1.1.1.1 >/dev/null 2>&1; then
  warn "No internet yet. Temporarily plug the Pi's built-in port into your old router"
  warn "or Starlink, run 'udhcpc -i eth0' (or set WAN to eth0), then re-run this script."
  exit 1
fi

say "Installing packages..."
$PKG_UPDATE
for p in kmod-usb-net-rtl8152 kmod-usb-net-asix-ax88179 kmod-usb-net-cdc-ether \
         kmod-usb-net-cdc-ncm kmod-sched-cake kmod-ifb sqm-scripts luci-app-sqm \
         bash fping iperf3 ethtool irqbalance curl ca-bundle; do
  $PKG_ADD "$p" >/dev/null 2>&1 && echo "  + $p" || echo "  - $p (skipped / not available)"
done
if [ "$INSTALL_DOH" = "1" ]; then
  $PKG_ADD https-dns-proxy luci-app-https-dns-proxy >/dev/null 2>&1 && echo "  + https-dns-proxy" || true
fi

sleep 2
if ! ip link show "$WAN_DEV" >/dev/null 2>&1; then
  warn "Interface $WAN_DEV not found. Plug in the USB adapter, wait 5s, then check: ip link"
  warn "If it shows another name, re-run with WAN_DEV=<name>."
  exit 1
fi

# --- network ------------------------------------------------------------------
say "Configuring LAN ($LAN_IP on built-in port) and WAN ($WAN_DEV, DHCP from Starlink)..."
uci set network.lan.ipaddr="$LAN_IP"
uci set network.wan=interface
uci set network.wan.device="$WAN_DEV"
uci set network.wan.proto='dhcp'
uci set network.wan.peerdns='0'
uci -q delete network.wan.dns || true
uci add_list network.wan.dns="$DNS1"
uci add_list network.wan.dns="$DNS2"
# Starlink hands out IPv6 with a delegated prefix; dhcpv6 picks it up
uci set network.wan6=interface
uci set network.wan6.device="$WAN_DEV"
uci set network.wan6.proto='dhcpv6'
uci set network.wan6.reqprefix='auto'
uci set network.wan6.peerdns='0'
uci -q delete network.wan6.dns || true
uci add_list network.wan6.dns="$DNS6_1"
uci add_list network.wan6.dns="$DNS6_2"
# Spread packet work across all CPU cores
uci set network.globals.packet_steering='1'
uci commit network

# Firewall: make sure wan/wan6 are in the wan zone; flow offloading OFF (it bypasses SQM)
WAN_ZONE="$(uci show firewall | sed -n "s/^firewall\.\(@zone\[[0-9]*\]\)\.name='wan'$/\1/p" | head -n1)"
if [ -n "$WAN_ZONE" ]; then
  uci -q del_list firewall."$WAN_ZONE".network='wan'  || true
  uci -q del_list firewall."$WAN_ZONE".network='wan6' || true
  uci add_list firewall."$WAN_ZONE".network='wan'
  uci add_list firewall."$WAN_ZONE".network='wan6'
fi
uci set firewall.@defaults[0].flow_offloading='0'
uci set firewall.@defaults[0].flow_offloading_hw='0'
uci commit firewall

/etc/init.d/irqbalance enable 2>/dev/null || true
uci -q set irqbalance.irqbalance.enabled='1' && uci commit irqbalance || true

# --- SQM / CAKE ---------------------------------------------------------------
say "Configuring SQM (CAKE) on $WAN_DEV..."
cat > /etc/config/sqm <<EOF
config queue 'wan'
	option enabled '1'
	option interface '$WAN_DEV'
	option download '$((DL_BASE_MBPS * 1000))'
	option upload '$((UL_BASE_MBPS * 1000))'
	option qdisc 'cake'
	option script 'piece_of_cake.qos'
	option linklayer 'none'
	option debug_logging '0'
	option verbosity '5'
	option qdisc_advanced '1'
	option squash_dscp '1'
	option squash_ingress '1'
	option ingress_ecn 'ECN'
	option egress_ecn 'NOECN'
	option qdisc_really_really_advanced '1'
	option iqdisc_opts 'nat dual-dsthost ingress'
	option eqdisc_opts 'nat dual-srchost ack-filter'
EOF
/etc/init.d/sqm enable

# --- cake-autorate --------------------------------------------------------------
say "Installing cake-autorate (lynxthecat/cake-autorate)..."
if [ ! -d /root/cake-autorate ]; then
  wget -qO /tmp/cake-autorate_setup.sh \
    https://raw.githubusercontent.com/lynxthecat/cake-autorate/master/setup.sh
  # The upstream installer asks a couple of questions; answer with defaults.
  printf '\n\n\n\n\n' | sh /tmp/cake-autorate_setup.sh || warn "cake-autorate installer reported an issue — check /root/cake-autorate"
fi

if [ -d /root/cake-autorate ]; then
  say "Writing Starlink-tuned cake-autorate config..."
  sed -e "s/__WAN__/$WAN_DEV/g" \
      -e "s/__DL_MIN__/$((DL_MIN_MBPS * 1000))/" \
      -e "s/__DL_BASE__/$((DL_BASE_MBPS * 1000))/" \
      -e "s/__DL_MAX__/$((DL_MAX_MBPS * 1000))/" \
      -e "s/__UL_MIN__/$((UL_MIN_MBPS * 1000))/" \
      -e "s/__UL_BASE__/$((UL_BASE_MBPS * 1000))/" \
      -e "s/__UL_MAX__/$((UL_MAX_MBPS * 1000))/" \
      "$HERE/cake-autorate-starlink.conf.sh" > /root/cake-autorate/config.primary.sh
  [ -x /etc/init.d/cake-autorate ] && /etc/init.d/cake-autorate enable
else
  warn "cake-autorate not installed — SQM will still work with fixed rates."
fi

# --- stats endpoint for the dashboard ----------------------------------------
say "Installing read-only stats endpoint at http://$LAN_IP/cgi-bin/sqm-stats ..."
mkdir -p /www/cgi-bin
sed "s/__WAN__/$WAN_DEV/g" "$HERE/sqm-stats.cgi" > /www/cgi-bin/sqm-stats
chmod 755 /www/cgi-bin/sqm-stats
cp "$HERE/router-diag.sh" /root/router-diag.sh 2>/dev/null && chmod +x /root/router-diag.sh || true

# --- DNS over HTTPS -----------------------------------------------------------
if [ -x /etc/init.d/https-dns-proxy ]; then
  /etc/init.d/https-dns-proxy enable || true
fi

say "Restarting networking + SQM + cake-autorate (SSH may drop for a few seconds)..."
( /etc/init.d/network restart; sleep 8; /etc/init.d/firewall restart; /etc/init.d/sqm restart;
  [ -x /etc/init.d/cake-autorate ] && /etc/init.d/cake-autorate restart;
  [ -x /etc/init.d/https-dns-proxy ] && /etc/init.d/https-dns-proxy restart;
  /etc/init.d/irqbalance restart 2>/dev/null ) >/tmp/starlink-setup-restart.log 2>&1 &

cat <<EOF

=====================================================================
 DONE. Next steps:
  1. In the Starlink app: Settings > Advanced > Bypass Mode = ON
     (Gen 3: plug the USB adapter's cable into a Gen 3 router port.
      Gen 2: you need the Starlink Ethernet Adapter.)
     NOTE: turning bypass OFF later needs a factory reset of the Starlink router.
  2. Plug your old Wi-Fi router / mesh into the Pi's built-in port,
     set it to Access Point / Bridge mode (DHCP OFF).
  3. Run:   sh /root/router-diag.sh
  4. Test:  https://www.waveform.com/tools/bufferbloat   (aim for A / A+)
  5. Point the Starlink Monitor at http://$LAN_IP/cgi-bin/sqm-stats
=====================================================================
EOF
