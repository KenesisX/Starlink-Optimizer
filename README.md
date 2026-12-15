# Strikeback Starlink Optimizer

Two parts that work together:

| Part | Runs on | What it does |
|---|---|---|
| `router/` | Raspberry Pi 4/5 running **OpenWrt** (your new main router) | Bypass-mode WAN, SQM CAKE + **cake-autorate** tuned for Starlink, fast DNS, packet steering, stats endpoint |
| `dashboard/` | Any Linux box on your LAN (another Pi, a PC); ideally **wired** | Logs dish stats over gRPC, runs speed + bufferbloat tests, reads router shaper stats, and **tells you where your bottleneck is** |

```
Starlink dish ── Starlink router (BYPASS) ──► [USB3 gigabit adapter] Pi/OpenWrt [built-in port] ──► your Wi-Fi/mesh (AP mode) ──► devices
                                                       │
                                                  SQM CAKE + cake-autorate
```

---

## 1. Hardware you need

- Raspberry Pi **5** (best) or Pi 4 (fine up to ~250–300 Mbps with SQM), plus official PSU and a decent microSD card or SSD
- **USB 3 gigabit Ethernet adapter**. Realtek RTL8153 or ASIX AX88179 chips are plug-and-play.
- Cat6 cables
- Your existing router or mesh, which you'll switch to **Access Point mode**

> Starlink kit notes
> - **Gen 3 (current standard kit):** plug the Pi's USB adapter into either Ethernet port on the Gen 3 router.
> - **Gen 2 (rectangular dish/router):** you need the **Starlink Ethernet Adapter**.
> - **Mini:** use its Ethernet/USB-C output; bypass is in the app the same way.
> - Getting **out** of bypass mode later requires a **factory reset** of the Starlink router.

## 2. Router setup (OpenWrt on the Pi)

1. Download the OpenWrt **factory** image for your Pi from firmware-selector.openwrt.org (target `bcm27xx/bcm2711` for Pi 4, `bcm2712` for Pi 5) and flash it with Raspberry Pi Imager or balenaEtcher.
2. Boot the Pi. Plug a laptop into the **built-in** port and browse to `http://192.168.1.1`, then set a root password.
3. Give the Pi temporary internet so it can download packages. Either plug the USB adapter into your current router, or follow the script's prompt.
4. Copy the files over and run the setup:
   ```sh
   scp router/* root@192.168.1.1:/root/
   ssh root@192.168.1.1 'sh /root/setup-openwrt-starlink.sh'
   ```
   To customize, set environment variables first:
   ```sh
   ssh root@192.168.1.1 'DL_MAX_MBPS=300 UL_MAX_MBPS=40 LAN_IP=192.168.50.1 sh /root/setup-openwrt-starlink.sh'
   ```
5. In the **Starlink app**, go to **Settings → Advanced → Bypass Mode → ON**.
6. Put your old router or mesh in **AP/bridge mode** (DHCP off) and connect it to the Pi's built-in port.
7. Check that everything came up:
   ```sh
   ssh root@192.168.1.1 'sh /root/router-diag.sh'
   ```
8. Test at https://www.waveform.com/tools/bufferbloat. **You want an A or A+.**

### Tuning cake-autorate
Edit `/root/cake-autorate/config.primary.sh` (rates are in kbps), then run `/etc/init.d/cake-autorate restart`.

| Symptom | Change |
|---|---|
| Speed tests look capped below what the app shows | Raise `max_dl_shaper_rate_kbps` by about 20% |
| Lag still spikes during downloads | Lower `max_*`, or lower `dl_owd_delta_delay_thr_ms` (uncomment it) |
| Speeds drop too far during busy times | Raise `min_dl_shaper_rate_kbps` a little |

The config turns on **Starlink satellite-switch compensation** (`sss_compensation`). Starlink switches satellites at 12, 27, 42 and 57 seconds past each minute. This setting tells cake-autorate to ignore those predictable latency spikes so it doesn't throttle you for nothing. Option names can change between cake-autorate versions, so check `/root/cake-autorate/defaults.sh` after an upgrade.

## 3. Dashboard (Starlink Monitor)

```bash
cd dashboard
sudo ./install.sh                       # venv + systemd service, starts on boot
# then open  http://<that-machine-ip>:8088
```

Preview it with fake data (no dish needed):
```bash
pip install flask waitress
python3 app.py --demo                   # http://localhost:8088
```

CLI:
```bash
.venv/bin/python app.py --check         # bottleneck diagnosis in the terminal
.venv/bin/python app.py --run-test      # one speed + bufferbloat test
```

Edit `config.json`:

| Key | Meaning |
|---|---|
| `router_stats_url` | `http://192.168.1.1/cgi-bin/sqm-stats` (installed by the router script) |
| `sqm_max_down_mbps` / `sqm_max_up_mbps` | Your cake-autorate max values, used to detect "you're hitting your own ceiling" |
| `speedtest_interval_min` | Default 120. Set 0 to run tests only when you press the button |
| `speedtest_seconds_down` / `_up`, `speedtest_max_mb` | Test length and data cap per test |

Any key can also be set as an env var: `SLM_PORT=9000`, `SLM_ROUTER_STATS_URL=...`

### What the bottleneck finder checks
- **Sky & dish:** obstruction %, ping drop rate, dish alerts (thermal throttle, slow Ethernet, water, mast tilt…)
- **Starlink network:** evening vs off-peak speed (congestion), high PoP latency
- **Your router:** bufferbloat grade, hitting the SQM ceiling, cake-autorate stopped, router CPU maxed
- **Your LAN/devices:** WAN linked below gigabit, other devices hogging bandwidth during tests, and cases where the dish delivered much more than this computer ever gets (router CPU, cable, or Wi-Fi hop)

### Extras
- `GET /metrics` is a Prometheus endpoint, so you can feed it into Grafana
- `GET /api/export.csv` exports all speed tests
- JSON API: `/api/live`, `/api/history?hours=24`, `/api/speedtests`, `/api/hourly`, `/api/diagnose`, `POST /api/test`

### Notes
- Speed tests use Cloudflare's speed endpoints and keep the line busy about 14 seconds, roughly 100–300 MB per test. At every 2 hours that's about 1–3 GB/day. Fine on unlimited plans; raise the interval on capped ones.
- Run the monitor on a **wired** machine. Otherwise you're measuring your Wi-Fi, which is a valid test but a different one.
- The dish API (`192.168.100.1:9200`) is reachable through the OpenWrt router by default in bypass mode. If it isn't, check `ping 192.168.100.1` from the monitor box.

## 4. Other speed tips (no hardware needed)
1. Clear the obstruction map. This is the biggest single fix.
2. Wire anything that doesn't move. Use 5/6 GHz Wi-Fi, and mesh with **Ethernet backhaul**.
3. Schedule backups and game updates overnight. 7–11 pm is the congested window.
4. Leave flow offloading **off** when SQM is on (it skips the shaper).
5. Make sure the WAN link shows 1000 Mbps. A link stuck at 100 Mbps means a bad cable or a USB 2 port.
6. Starlink uses CGNAT, so port forwarding doesn't work. Use Tailscale or Cloudflare Tunnel for remote access.
7. Keep Starlink snow melt on automatic, and keep the router and PSU ventilated.
