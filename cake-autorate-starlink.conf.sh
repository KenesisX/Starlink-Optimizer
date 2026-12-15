#!/bin/bash
# cake-autorate config tuned for Starlink. Installed as /root/cake-autorate/config.primary.sh
# Rates are in kbps. Restart after edits:  /etc/init.d/cake-autorate restart
# Full option list (check after upgrades): /root/cake-autorate/defaults.sh

# --- interfaces (sqm-scripts creates ifb4<wan> for download shaping) ---
dl_if=ifb4__WAN__
ul_if=__WAN__

adjust_dl_shaper_rate=1
adjust_ul_shaper_rate=1

# --- shaper limits ---
# min  = the rate it falls back to when latency spikes (keep it low, Starlink can dip hard)
# base = where it sits when the line is idle
# max  = ceiling; set ~10% above the best speed you ever measure
min_dl_shaper_rate_kbps=__DL_MIN__
base_dl_shaper_rate_kbps=__DL_BASE__
max_dl_shaper_rate_kbps=__DL_MAX__

min_ul_shaper_rate_kbps=__UL_MIN__
base_ul_shaper_rate_kbps=__UL_BASE__
max_ul_shaper_rate_kbps=__UL_MAX__

# Above this much traffic the link counts as "busy" and the rate can climb
connection_active_thr_kbps=2000

# fping works everywhere; tsping is more precise if you install it
pinger_binary=fping

# --- Starlink satellite-switch compensation ---
# Starlink re-assigns satellites at 12, 27, 42 and 57 seconds past each minute,
# which causes a short latency spike. These settings tell cake-autorate to
# ignore those predictable spikes instead of throttling. (Ignored by versions
# that don't support it.)
sss_compensation=1
sss_times_s=("12.0" "27.0" "42.0" "57.0")
sss_compensation_pre_duration_ms=300
sss_compensation_post_duration_ms=200

# --- latency thresholds (optional tuning) ---
# Raise these if speeds get throttled too much; lower for tighter gaming latency.
# dl_owd_delta_delay_thr_ms=30.0
# ul_owd_delta_delay_thr_ms=30.0

# Keep logs small on SD cards
log_to_file=1
log_file_max_size_KB=2000
