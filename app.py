#!/usr/bin/env python3
"""
Strikeback Starlink Monitor
---------------------------
Logs dish stats (gRPC at 192.168.100.1:9200), runs speed + bufferbloat tests,
reads your router's SQM shaper stats, and tells you where the bottleneck is.

  python3 app.py                 # run the dashboard  (http://<this-box>:8088)
  python3 app.py --demo          # fake data, no dish needed (preview)
  python3 app.py --check         # print the bottleneck diagnosis and exit
  python3 app.py --run-test      # run one speed/bufferbloat test and exit
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import socket
import sqlite3
import statistics
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CF = "https://speed.cloudflare.com"
UA = {"User-Agent": "strikeback-starlink-monitor/1.0"}

DEFAULTS = {
    "dish_target": "192.168.100.1:9200",
    "db_path": str(HERE / "starlink.db"),
    "listen": "0.0.0.0",
    "port": 8088,
    "poll_seconds": 5,
    "speedtest_interval_min": 120,       # 0 = only manual tests
    "speedtest_seconds_down": 8,         # keep the line busy this long (for bufferbloat)
    "speedtest_seconds_up": 6,
    "speedtest_max_mb": 250,             # hard data cap per direction per test
    "speedtest_streams": 4,
    "speedtest_timeout_s": 60,
    "latency_host": "1.1.1.1",
    "latency_port": 443,
    "router_stats_url": "",              # e.g. http://192.168.1.1/cgi-bin/sqm-stats
    "sqm_max_down_mbps": 0,              # your cake-autorate max (0 = unknown)
    "sqm_max_up_mbps": 0,
    "retention_days": 30,
    "evening_hours": [19, 20, 21, 22, 23],
}

STATE: dict = {"dish": None, "dish_error": None, "router": None, "router_error": None,
               "test": {"running": False, "phase": "", "started": None}, "demo": False,
               "started": time.time()}
STOP = threading.Event()
TEST_LOCK = threading.Lock()

ALERT_HELP = {
    "motors_stuck": ("crit", "Dish motors stuck", "Check nothing is blocking the dish from tilting; reboot from the app."),
    "thermal_throttle": ("warn", "Dish is thermal throttling", "It's too hot — speeds are cut. Give it airflow / shade around the mount."),
    "thermal_shutdown": ("crit", "Dish thermal shutdown", "Dish overheated and shut off."),
    "mast_not_near_vertical": ("warn", "Mast not vertical", "Re-level the mount; a tilted mast hurts the satellite view."),
    "unexpected_location": ("warn", "Unexpected location", "Dish is outside your service address — speeds may be limited."),
    "slow_ethernet_speeds": ("crit", "Slow Ethernet to the dish", "A cable or port is linking below gigabit. Replace the cable / adapter, check connectors for water."),
    "slow_ethernet_speeds_100": ("crit", "Ethernet stuck at 100 Mbps", "Replace the Ethernet cable/adapter — this caps you at 100 Mbps."),
    "install_pending": ("info", "Firmware update pending", "Let it reboot overnight to install."),
    "is_heating": ("info", "Snow melt heating", "Normal in cold weather; uses more power."),
    "power_supply_thermal_throttle": ("warn", "Power supply throttling", "Move the power supply / router somewhere cooler and ventilated."),
    "is_power_save_idle": ("info", "Power save idle", "Sleep schedule is on in the app — disable if you need 24/7."),
    "dish_water_detected": ("crit", "Water detected", "Water in the dish/cable — dry the connectors, check the seals."),
    "router_water_detected": ("crit", "Water in router", "Move the router away from moisture."),
    "upsu_router_port_slow": ("warn", "Router port slow", "Check the cable between the dish power supply and router."),
}


# ----------------------------------------------------------------------------- config
def load_config(path: str | None) -> dict:
    cfg = dict(DEFAULTS)
    p = Path(path) if path else HERE / "config.json"
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    for k, v in DEFAULTS.items():
        env = os.environ.get("SLM_" + k.upper())
        if env is None:
            continue
        if isinstance(v, bool):
            cfg[k] = env.lower() in ("1", "true", "yes")
        elif isinstance(v, int):
            cfg[k] = int(env)
        elif isinstance(v, float):
            cfg[k] = float(env)
        elif isinstance(v, list):
            cfg[k] = json.loads(env)
        else:
            cfg[k] = env
    return cfg


# ----------------------------------------------------------------------------- db
SCHEMA = """
CREATE TABLE IF NOT EXISTS dish(
  ts REAL PRIMARY KEY, state TEXT, latency_ms REAL, drop_rate REAL,
  down_bps REAL, up_bps REAL, obstructed_frac REAL, currently_obstructed INTEGER,
  uptime_s REAL, alerts TEXT);
CREATE TABLE IF NOT EXISTS speedtest(
  ts REAL PRIMARY KEY, down_mbps REAL, up_mbps REAL, idle_ms REAL,
  loaded_down_ms REAL, loaded_up_ms REAL, grade TEXT,
  bg_down_mbps REAL, bg_up_mbps REAL, shaper_dl_mbps REAL, shaper_ul_mbps REAL,
  error TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS router(
  ts REAL PRIMARY KEY, dl_rate_mbps REAL, ul_rate_mbps REAL, load1 REAL, cpu_temp_c REAL);
CREATE INDEX IF NOT EXISTS dish_ts ON dish(ts);
"""


class DB:
    def __init__(self, path: str):
        self.lock = threading.Lock()
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)

    def q(self, sql: str, args=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def x(self, sql: str, args=()):
        with self.lock:
            self.c.execute(sql, args)
            self.c.commit()

    def many(self, sql: str, rows):
        with self.lock:
            self.c.executemany(sql, rows)
            self.c.commit()


def store_dish(db: DB, s: dict):
    db.x("INSERT OR REPLACE INTO dish VALUES(?,?,?,?,?,?,?,?,?,?)",
         (s["ts"], s["state"], s["latency_ms"], s["drop_rate"], s["down_bps"], s["up_bps"],
          s["obstructed_frac"], s["currently_obstructed"], s["uptime_s"], json.dumps(s["alerts"])))


# ----------------------------------------------------------------------------- dish
class DishClient:
    def __init__(self, target: str):
        self.target, self.err, self.sg, self.ctx = target, None, None, None
        try:
            import starlink_grpc  # pip install starlink-grpc-core
            self.sg = starlink_grpc
            self.ctx = starlink_grpc.ChannelContext(target=target)
        except Exception as e:  # noqa: BLE001
            self.err = f"starlink-grpc-core not installed ({e}). Run: pip install starlink-grpc-core"

    def poll(self) -> dict | None:
        if not self.sg:
            return None
        try:
            data = self.sg.status_data(context=self.ctx)
            status, alerts = data[0], data[2]
        except Exception as e:  # noqa: BLE001
            self.err = f"Can't reach dish at {self.target}: {e}"
            return None
        self.err = None
        return {
            "ts": time.time(),
            "state": status.get("state"),
            "latency_ms": status.get("pop_ping_latency_ms"),
            "drop_rate": status.get("pop_ping_drop_rate"),
            "down_bps": status.get("downlink_throughput_bps"),
            "up_bps": status.get("uplink_throughput_bps"),
            "obstructed_frac": status.get("fraction_obstructed"),
            "currently_obstructed": int(bool(status.get("currently_obstructed"))),
            "uptime_s": status.get("uptime"),
            "software": status.get("software_version"),
            "hardware": status.get("hardware_version"),
            "azimuth": status.get("direction_azimuth"),
            "elevation": status.get("direction_elevation"),
            "gps_sats": status.get("gps_sats"),
            "alerts": [k.replace("alert_", "", 1) for k, v in (alerts or {}).items() if v],
        }


def _demo_profile(t: float) -> dict:
    """Synthetic dish sample: evening congestion + occasional obstruction."""
    h = datetime.fromtimestamp(t).hour + datetime.fromtimestamp(t).minute / 60
    eve = math.exp(-((h - 21) ** 2) / 6)                  # peaks ~9pm
    obstructed = random.random() < 0.015
    lat = 32 + 22 * eve + random.gauss(0, 4) + (60 if obstructed else 0)
    use = random.random()
    down = (max(0.2, random.gauss(4, 3)) if use < 0.8 else random.uniform(40, 210 - 110 * eve)) * 1e6
    up = max(0.05, random.gauss(0.6, 0.4)) * 1e6
    return {"ts": t, "state": "CONNECTED", "latency_ms": max(18, lat),
            "drop_rate": min(1, max(0, random.gauss(0.004 + 0.01 * eve, 0.004) + (0.5 if obstructed else 0))),
            "down_bps": down, "up_bps": up, "obstructed_frac": 0.018,
            "currently_obstructed": int(obstructed), "uptime_s": t - STATE["started"] + 86400 * 3,
            "software": "demo-firmware", "hardware": "rev4_prod (demo)", "azimuth": 12.0,
            "elevation": 64.0, "gps_sats": 11, "alerts": []}


class DemoDish:
    err = None

    def poll(self):
        return _demo_profile(time.time())


def seed_demo(db: DB):
    if db.q("SELECT COUNT(*) n FROM dish")[0]["n"] > 100:
        return
    now = time.time()
    db.many("INSERT OR REPLACE INTO dish VALUES(?,?,?,?,?,?,?,?,?,?)",
            [(s["ts"], s["state"], s["latency_ms"], s["drop_rate"], s["down_bps"], s["up_bps"],
              s["obstructed_frac"], s["currently_obstructed"], s["uptime_s"], "[]")
             for s in (_demo_profile(now - i * 60) for i in range(7 * 1440, 0, -1))])
    rows = []
    for i in range(7 * 12, 0, -1):
        t = now - i * 7200 + random.uniform(-600, 600)
        h = datetime.fromtimestamp(t).hour
        eve = math.exp(-((h - 21) ** 2) / 6)
        fixed = i < 30  # last few days: SQM turned on -> good grades
        idle = random.gauss(34, 4) + 15 * eve
        ld = idle + (random.uniform(4, 20) if fixed else random.uniform(90, 260))
        lu = idle + (random.uniform(6, 25) if fixed else random.uniform(150, 420))
        rows.append((t, max(8, random.gauss(165 - 95 * eve, 20)) * (0.9 if fixed else 1),
                     max(2, random.gauss(19 - 6 * eve, 3)), idle, ld, lu, grade_of(idle, max(ld, lu)),
                     max(0, random.gauss(6, 5)), max(0, random.gauss(0.6, 0.4)),
                     225.0 if fixed else None, 32.0 if fixed else None, None, "demo"))
    db.many("INSERT OR REPLACE INTO speedtest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)


# ----------------------------------------------------------------------------- router
def _rate_to_mbps(s) -> float | None:
    if not s:
        return None
    s = str(s).strip()
    mult = {"Gbit": 1000, "Mbit": 1, "Kbit": 0.001, "bit": 1e-6}
    for suf, m in mult.items():
        if s.endswith(suf):
            try:
                return float(s[: -len(suf)]) * m
            except ValueError:
                return None
    return None


def poll_router(cfg: dict) -> dict | None:
    url = cfg.get("router_stats_url")
    if STATE["demo"] and not url:
        return {"dl_rate_mbps": round(random.uniform(140, 225), 1), "ul_rate_mbps": round(random.uniform(18, 32), 1),
                "autorate": "running", "load1": round(random.uniform(0.2, 0.9), 2), "cpu_temp_c": 52,
                "link_mbps": 1000, "dl_drops": 1234, "ul_drops": 87}
    if not url:
        return None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=3) as r:
            d = json.loads(r.read().decode())
        d["dl_rate_mbps"] = _rate_to_mbps(d.get("dl_rate"))
        d["ul_rate_mbps"] = _rate_to_mbps(d.get("ul_rate"))
        STATE["router_error"] = None
        return d
    except Exception as e:  # noqa: BLE001
        STATE["router_error"] = f"Router stats unavailable ({e})"
        return None


# ----------------------------------------------------------------------------- tests
def tcp_rtt(host: str, port: int, timeout: float = 2.0) -> float | None:
    t = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
        return (time.perf_counter() - t) * 1000
    except OSError:
        return None


def sample_latency(cfg: dict, n: int = 10, gap: float = 0.2) -> float | None:
    vals = []
    for _ in range(n):
        r = tcp_rtt(cfg["latency_host"], cfg["latency_port"])
        if r is not None:
            vals.append(r)
        time.sleep(gap)
    return statistics.median(vals) if vals else None


def transfer(cfg: dict, direction: str) -> float:
    """Saturate the link for N seconds with parallel streams; return Mbps."""
    streams = max(1, int(cfg["speedtest_streams"]))
    secs = cfg["speedtest_seconds_down"] if direction == "down" else cfg["speedtest_seconds_up"]
    cap = cfg["speedtest_max_mb"] * 1_000_000
    chunk = 10_000_000 if direction == "down" else 2_000_000
    payload = b"0" * chunk if direction == "up" else b""
    lock, got, first, errs = threading.Lock(), [0], [None], []
    deadline = time.perf_counter() + secs + 2  # +2s for TLS/slow start

    def one():
        while time.perf_counter() < deadline and got[0] < cap:
            try:
                if direction == "down":
                    req = urllib.request.Request(f"{CF}/__down?bytes={chunk}", headers=UA)
                    with urllib.request.urlopen(req, timeout=cfg["speedtest_timeout_s"]) as r:
                        while True:
                            ch = r.read(65536)
                            if not ch:
                                break
                            with lock:
                                if first[0] is None:
                                    first[0] = time.perf_counter()
                                got[0] += len(ch)
                            if time.perf_counter() >= deadline or got[0] >= cap:
                                return
                else:
                    req = urllib.request.Request(f"{CF}/__up", data=payload, method="POST",
                                                 headers={**UA, "Content-Type": "application/octet-stream"})
                    with lock:
                        if first[0] is None:
                            first[0] = time.perf_counter()
                    with urllib.request.urlopen(req, timeout=cfg["speedtest_timeout_s"]) as r:
                        r.read()
                    with lock:
                        got[0] += chunk
            except Exception as e:  # noqa: BLE001
                errs.append(e)
                return

    threads = [threading.Thread(target=one, daemon=True) for _ in range(streams)]
    start = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if got[0] == 0:
        raise RuntimeError(f"{direction}load failed: {errs[0] if errs else 'no data'}")
    return got[0] * 8 / max(time.perf_counter() - (first[0] or start), 1e-3) / 1e6


def under_load(cfg: dict, direction: str) -> tuple[float, float | None]:
    out, samples, done = {}, [], threading.Event()

    def work():
        try:
            out["mbps"] = transfer(cfg, direction)
        except Exception as e:  # noqa: BLE001
            out["err"] = e
        finally:
            done.set()

    threading.Thread(target=work, daemon=True).start()
    done.wait(0.4)  # let the pipe start filling
    while not done.is_set():
        r = tcp_rtt(cfg["latency_host"], cfg["latency_port"])
        if r is not None:
            samples.append(r)
        done.wait(0.25)
    if "err" in out:
        raise out["err"]
    return out["mbps"], (statistics.median(samples) if samples else None)


def grade_of(idle, loaded) -> str:
    if idle is None or loaded is None:
        return "?"
    d = max(0.0, loaded - idle)
    for lim, g in ((5, "A+"), (30, "A"), (60, "B"), (200, "C"), (400, "D")):
        if d < lim:
            return g
    return "F"


def run_speedtest(cfg: dict, db: DB, source: str = "manual") -> dict | None:
    if not TEST_LOCK.acquire(blocking=False):
        return None
    ts = time.time()
    dish = STATE.get("dish") or {}
    bg_down = (dish.get("down_bps") or 0) / 1e6
    bg_up = (dish.get("up_bps") or 0) / 1e6
    rt = STATE.get("router") or {}
    res = {"ts": ts, "down_mbps": None, "up_mbps": None, "idle_ms": None, "loaded_down_ms": None,
           "loaded_up_ms": None, "grade": "?", "bg_down_mbps": bg_down, "bg_up_mbps": bg_up,
           "shaper_dl_mbps": rt.get("dl_rate_mbps"), "shaper_ul_mbps": rt.get("ul_rate_mbps"),
           "error": None, "source": source}
    try:
        STATE["test"] = {"running": True, "phase": "Measuring idle latency", "started": ts}
        if STATE["demo"]:
            time.sleep(2)
            STATE["test"]["phase"] = "Download + loaded latency"
            time.sleep(2)
            STATE["test"]["phase"] = "Upload + loaded latency"
            time.sleep(2)
            idle = random.gauss(33, 3)
            res.update(down_mbps=random.gauss(150, 25), up_mbps=random.gauss(20, 3), idle_ms=idle,
                       loaded_down_ms=idle + random.uniform(3, 18), loaded_up_ms=idle + random.uniform(5, 25))
        else:
            res["idle_ms"] = sample_latency(cfg)
            STATE["test"]["phase"] = "Download + loaded latency"
            res["down_mbps"], res["loaded_down_ms"] = under_load(cfg, "down")
            STATE["test"]["phase"] = "Upload + loaded latency"
            res["up_mbps"], res["loaded_up_ms"] = under_load(cfg, "up")
        worst = max([v for v in (res["loaded_down_ms"], res["loaded_up_ms"]) if v is not None], default=None)
        res["grade"] = grade_of(res["idle_ms"], worst)
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
    finally:
        db.x("INSERT OR REPLACE INTO speedtest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
             tuple(res[k] for k in ("ts", "down_mbps", "up_mbps", "idle_ms", "loaded_down_ms", "loaded_up_ms",
                                    "grade", "bg_down_mbps", "bg_up_mbps", "shaper_dl_mbps", "shaper_ul_mbps",
                                    "error", "source")))
        STATE["test"] = {"running": False, "phase": "", "started": None, "last": res}
        TEST_LOCK.release()
    return res


# ----------------------------------------------------------------------------- analysis
GRADE_RANK = {"A+": 0, "A": 1, "B": 2, "C": 3, "D": 4, "F": 5, "?": -1}
LEVEL_RANK = {"crit": 3, "warn": 2, "info": 1, "ok": 0}


def _median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _pct(xs, p):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def diagnose(cfg: dict, db: DB) -> dict:
    now = time.time()
    F: list[dict] = []

    def add(level, area, title, detail, fix=""):
        F.append({"level": level, "area": area, "title": title, "detail": detail, "fix": fix})

    dish = db.q("SELECT * FROM dish WHERE ts>=? ORDER BY ts", (now - 86400,))
    tests = [t for t in db.q("SELECT * FROM speedtest WHERE ts>=? ORDER BY ts", (now - 7 * 86400,))
             if not t["error"] and t["down_mbps"]]
    errs = db.q("SELECT COUNT(*) n FROM speedtest WHERE ts>=? AND error IS NOT NULL", (now - 86400,))[0]["n"]
    st: dict = {"dish_samples_24h": len(dish), "tests_7d": len(tests)}

    # --- monitor itself
    recent = [d for d in dish if d["ts"] > now - 600]
    if not recent:
        add("crit", "Monitor", "No dish data in the last 10 minutes",
            STATE.get("dish_error") or "The dish at 192.168.100.1 isn't answering.",
            "From this computer run: ping 192.168.100.1. In bypass mode the dish is reached through your "
            "router's WAN — it works by default on OpenWrt. Wire this computer; make sure starlink-grpc-core is installed.")
    if errs >= 3:
        add("warn", "Monitor", f"{errs} speed tests failed in 24h",
            "Cloudflare test servers couldn't be reached or timed out.",
            "Check internet/DNS on this computer; raise speedtest_timeout_s if the link is slow.")

    # --- sky & dish
    if dish:
        lat = [d["latency_ms"] for d in dish]
        drop = [d["drop_rate"] for d in dish if d["drop_rate"] is not None]
        obs_now = dish[-1]["obstructed_frac"] or 0
        obs_pct = 100 * sum(d["currently_obstructed"] or 0 for d in dish) / len(dish)
        st.update(lat_med=_median(lat), lat_p95=_pct(lat, 0.95), drop_mean=(sum(drop) / len(drop)) if drop else None,
                  obstructed_frac=obs_now, obstructed_pct_24h=obs_pct,
                  dish_peak_down=max((d["down_bps"] or 0) for d in dish) / 1e6,
                  dish_peak_up=max((d["up_bps"] or 0) for d in dish) / 1e6)
        if obs_now >= 0.05:
            add("crit", "Sky & dish", f"Dish is {obs_now * 100:.1f}% obstructed",
                "Trees/roofline are blocking satellites, causing frequent dropouts.",
                "Open the obstruction map in the Starlink app and move the dish higher or to a clearer spot.")
        elif obs_now >= 0.01:
            add("warn", "Sky & dish", f"Dish is {obs_now * 100:.1f}% obstructed",
                "Small obstructions cause short drops that feel like lag or a 'slow router'.",
                "Check the app's obstruction map; even a pole mount a few feet higher can clear it.")
        else:
            add("ok", "Sky & dish", "Clear view of the sky", f"Obstruction {obs_now * 100:.2f}%.")
        dm = st["drop_mean"]
        if dm is not None and dm >= 0.05:
            add("crit", "Sky & dish", f"Ping drop rate {dm * 100:.1f}%",
                "Lots of lost packets between dish and Starlink's ground station.",
                "Fix obstructions first; check the cable for damage/water; reboot from the app.")
        elif dm is not None and dm >= 0.01:
            add("warn", "Sky & dish", f"Ping drop rate {dm * 100:.1f}%", "Some packet loss on the satellite link.",
                "Usually obstructions or weather. Compare with the obstruction map.")
        if st["lat_med"] and st["lat_med"] > 80:
            add("warn", "Starlink network", f"High dish latency ({st['lat_med']:.0f} ms median)",
                "Normal Starlink latency is roughly 25-60 ms.",
                "Can be congestion or a distant ground station; check if it's worse in the evening.")
        alerts = set()
        for d in dish[-60:]:
            try:
                alerts.update(json.loads(d["alerts"] or "[]"))
            except ValueError:
                pass
        for a in sorted(alerts):
            lvl, title, fix = ALERT_HELP.get(a, ("warn", f"Dish alert: {a}", "See the Starlink app for details."))
            add(lvl, "Sky & dish", title, f"Dish reported alert '{a}'.", fix)

    # --- router / bufferbloat
    if tests:
        last = tests[-3:]
        worst = max(last, key=lambda t: GRADE_RANK.get(t["grade"], -1))
        st.update(test_down_med=_median([t["down_mbps"] for t in tests]),
                  test_up_med=_median([t["up_mbps"] for t in tests]), last_grade=tests[-1]["grade"])
        bloat = (max(worst["loaded_down_ms"] or 0, worst["loaded_up_ms"] or 0) - (worst["idle_ms"] or 0))
        g = worst["grade"]
        if GRADE_RANK.get(g, -1) >= 3:
            add("crit" if GRADE_RANK[g] >= 4 else "warn", "Your router",
                f"Bufferbloat grade {g} (+{bloat:.0f} ms when busy)",
                "When the line is busy, your router lets queues fill and ping balloons. This is the lag you feel "
                "during calls/gaming while something downloads.",
                "Turn on SQM with CAKE + cake-autorate (router/setup-openwrt-starlink.sh). Target grade A or A+.")
        elif GRADE_RANK.get(g, -1) >= 0:
            add("ok", "Your router", f"Bufferbloat grade {g}", f"Only +{bloat:.0f} ms under load — SQM is doing its job.")

        # shaper ceiling
        mx = cfg.get("sqm_max_down_mbps") or 0
        shp = [t["shaper_dl_mbps"] for t in last if t["shaper_dl_mbps"]]
        if mx and st["test_down_med"] and st["test_down_med"] >= 0.9 * mx:
            add("warn", "Your router", "Speed tests are hitting your SQM ceiling",
                f"Tests median {st['test_down_med']:.0f} Mbps vs max_dl_shaper_rate {mx} Mbps.",
                "Raise max_dl_shaper_rate_kbps in /root/cake-autorate/config.primary.sh by ~20%.")
        elif shp and st["test_down_med"] and abs(st["test_down_med"] - _median(shp)) / _median(shp) < 0.08 \
                and GRADE_RANK.get(g, 9) <= 1:
            add("info", "Your router", "Speed is pinned to the shaper rate",
                "That's expected with SQM — it trades a few Mbps for low latency.",
                "If you want more top speed, raise max_*_shaper_rate_kbps a bit and re-check the grade.")

        # congestion (time of day)
        ev = [t["down_mbps"] for t in tests if datetime.fromtimestamp(t["ts"]).hour in cfg["evening_hours"]]
        off = [t["down_mbps"] for t in tests if 1 <= datetime.fromtimestamp(t["ts"]).hour <= 16]
        if len(ev) >= 2 and len(off) >= 2:
            e_m, o_m = _median(ev), _median(off)
            st.update(evening_down_med=e_m, offpeak_down_med=o_m)
            if e_m < 0.6 * o_m:
                add("warn", "Starlink network", f"Evening slowdown: {e_m:.0f} vs {o_m:.0f} Mbps off-peak",
                    "Speed drops a lot from 7-11 pm. That's cell congestion on Starlink's side, not your gear.",
                    "Schedule big downloads/backups overnight. Residential Lite plans get deprioritized most at peak.")
            else:
                add("ok", "Starlink network", "No major evening congestion",
                    f"Evening {e_m:.0f} Mbps vs off-peak {o_m:.0f} Mbps.")

        # LAN / devices
        bg = _median([t["bg_down_mbps"] for t in tests])
        if bg and st["test_down_med"] and bg > 0.25 * st["test_down_med"]:
            add("warn", "Your LAN / devices", f"Other devices were using ~{bg:.0f} Mbps during tests",
                "Background traffic (streams, game updates, cloud backup) is eating bandwidth.",
                "Find the hog in your router's traffic stats; pause auto-updates/backups or schedule them overnight.")
        peak = st.get("dish_peak_down")
        if peak and st["test_down_med"] and len(tests) >= 3 and peak > 1.6 * st["test_down_med"] and peak > 50:
            add("warn", "Your LAN / devices",
                f"Dish has delivered {peak:.0f} Mbps but this monitor averages {st['test_down_med']:.0f}",
                "The satellite link is faster than what reaches this computer, so something in between is slowing it.",
                "Check: Ethernet linking at 1000 Mbps (not 100), router CPU maxed during tests (run router-diag.sh), "
                "Wi-Fi hop/mesh backhaul, or SQM max rate set too low.")
        if st["test_down_med"] and st["test_down_med"] < 25:
            add("info", "Starlink network", f"Low overall speed ({st['test_down_med']:.0f} Mbps median)",
                "Below typical residential Starlink performance.",
                "Check your plan tier and the obstruction map; compare with the speed test in the Starlink app.")
    else:
        add("info", "Monitor", "No speed tests yet", "Run one with the button, or wait for the scheduler.",
            "Speed tests use Cloudflare and keep the line busy ~14 s (100-300 MB each).")

    # router health
    rt = STATE.get("router")
    if rt:
        if (rt.get("load1") or 0) > 3.2:
            add("warn", "Your router", f"Router CPU load {rt['load1']}",
                "The Pi is maxed out. SQM at high speeds is CPU-heavy.", "Use a Pi 5, enable packet steering + irqbalance.")
        if rt.get("link_mbps") and rt["link_mbps"] < 1000:
            add("crit", "Your LAN / devices", f"Router WAN linked at {rt['link_mbps']} Mbps",
                "The cable/adapter between Starlink and your router isn't running at gigabit.",
                "Use a USB 3 (blue) port and a Cat6 cable; replace the adapter if it persists.")
        if rt.get("autorate") and rt["autorate"] != "running":
            add("warn", "Your router", "cake-autorate is not running",
                "SQM is stuck at a fixed rate, which is too slow or too bloated for Starlink's changing speed.",
                "ssh root@router '/etc/init.d/cake-autorate start'")

    bad = [f for f in F if f["level"] in ("crit", "warn")]
    if bad:
        top = max(bad, key=lambda f: LEVEL_RANK[f["level"]])
        verdict = {"category": top["area"], "level": top["level"],
                   "headline": f"Main bottleneck: {top['area']} — {top['title']}"}
    else:
        verdict = {"category": "None", "level": "ok", "headline": "No bottleneck detected — your setup looks healthy."}
    F.sort(key=lambda f: -LEVEL_RANK[f["level"]])
    return {"verdict": verdict, "findings": F, "stats": st, "generated": now}


# ----------------------------------------------------------------------------- loops
def poller(cfg, db, dish):
    last_router = 0.0
    while not STOP.is_set():
        s = dish.poll()
        if s:
            STATE["dish"], STATE["dish_error"] = s, None
            store_dish(db, s)
        else:
            STATE["dish_error"] = dish.err
        if time.time() - last_router >= 5:
            last_router = time.time()
            r = poll_router(cfg)
            STATE["router"] = r
            if r and r.get("dl_rate_mbps") is not None:
                db.x("INSERT OR REPLACE INTO router VALUES(?,?,?,?,?)",
                     (time.time(), r.get("dl_rate_mbps"), r.get("ul_rate_mbps"), r.get("load1"), r.get("cpu_temp_c")))
        STOP.wait(cfg["poll_seconds"])


def scheduler(cfg, db):
    interval = cfg["speedtest_interval_min"] * 60
    next_test = time.time() + 120
    last_clean = 0.0
    while not STOP.is_set():
        if interval > 0 and time.time() >= next_test:
            run_speedtest(cfg, db, source="scheduled")
            next_test = time.time() + interval
        if time.time() - last_clean > 86400:
            last_clean = time.time()
            cutoff = time.time() - cfg["retention_days"] * 86400
            for tbl in ("dish", "speedtest", "router"):
                db.x(f"DELETE FROM {tbl} WHERE ts<?", (cutoff,))
        STOP.wait(15)


# ----------------------------------------------------------------------------- web
def make_app(cfg, db):
    from flask import Flask, jsonify, request, send_from_directory

    app = Flask(__name__, static_folder=str(HERE / "static"))

    @app.get("/")
    def index():
        return send_from_directory(HERE / "static", "index.html")

    @app.get("/api/live")
    def live():
        return jsonify({k: STATE[k] for k in ("dish", "dish_error", "router", "router_error", "test", "demo")}
                       | {"config": {"interval_min": cfg["speedtest_interval_min"], "dish": cfg["dish_target"],
                                     "router_url": cfg["router_stats_url"]}})

    @app.get("/api/history")
    def history():
        hours = max(1, min(24 * 30, float(request.args.get("hours", 24))))
        since = time.time() - hours * 3600
        b = max(5, int(hours * 3600 / 300))
        rows = db.q(f"""SELECT CAST(ts/{b} AS INT)*{b} t, AVG(latency_ms) lat, MAX(latency_ms) lat_max,
                        AVG(drop_rate) dropr, AVG(down_bps)/1e6 down, MAX(down_bps)/1e6 down_max,
                        AVG(up_bps)/1e6 up, MAX(up_bps)/1e6 up_max, AVG(currently_obstructed) obs
                        FROM dish WHERE ts>=? GROUP BY CAST(ts/{b} AS INT) ORDER BY t""", (since,))
        rr = db.q(f"""SELECT CAST(ts/{b} AS INT)*{b} t, AVG(dl_rate_mbps) dl, AVG(ul_rate_mbps) ul
                      FROM router WHERE ts>=? GROUP BY CAST(ts/{b} AS INT) ORDER BY t""", (since,))
        return jsonify({"bucket_s": b, "dish": rows, "router": rr})

    @app.get("/api/speedtests")
    def speedtests():
        days = float(request.args.get("days", 7))
        return jsonify(db.q("SELECT * FROM speedtest WHERE ts>=? ORDER BY ts", (time.time() - days * 86400,)))

    @app.get("/api/hourly")
    def hourly():
        since = time.time() - 7 * 86400
        d = db.q("""SELECT CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) h,
                    AVG(latency_ms) lat, AVG(drop_rate) dropr FROM dish WHERE ts>=? GROUP BY h""", (since,))
        s = db.q("""SELECT CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INT) h,
                    AVG(down_mbps) down, AVG(up_mbps) up FROM speedtest WHERE ts>=? AND error IS NULL GROUP BY h""",
                 (since,))
        return jsonify({"dish": d, "tests": s})

    @app.get("/api/diagnose")
    def diag():
        return jsonify(diagnose(cfg, db))

    @app.route("/api/test", methods=["GET", "POST"])
    def test():
        if request.method == "POST":
            if STATE["test"]["running"]:
                return jsonify({"ok": False, "msg": "A test is already running"}), 409
            threading.Thread(target=run_speedtest, args=(cfg, db, "manual"), daemon=True).start()
            time.sleep(0.2)
            return jsonify({"ok": True})
        return jsonify(STATE["test"])

    @app.get("/api/export.csv")
    def export():
        rows = db.q("SELECT * FROM speedtest ORDER BY ts")
        cols = list(rows[0].keys()) if rows else ["ts"]
        lines = [",".join(["time"] + cols)]
        for r in rows:
            lines.append(",".join([datetime.fromtimestamp(r["ts"]).isoformat(timespec="seconds")] +
                                  ["" if r[c] is None else str(r[c]) for c in cols]))
        return app.response_class("\n".join(lines), mimetype="text/csv",
                                  headers={"Content-Disposition": "attachment; filename=starlink-speedtests.csv"})

    @app.get("/metrics")
    def metrics():
        d, r = STATE.get("dish") or {}, STATE.get("router") or {}
        out = []

        def m(name, val, help_):
            if val is not None:
                out.append(f"# HELP {name} {help_}\n# TYPE {name} gauge\n{name} {float(val)}")
        m("starlink_latency_ms", d.get("latency_ms"), "PoP ping latency")
        m("starlink_drop_rate", d.get("drop_rate"), "PoP ping drop rate")
        m("starlink_downlink_bps", d.get("down_bps"), "Current downlink throughput")
        m("starlink_uplink_bps", d.get("up_bps"), "Current uplink throughput")
        m("starlink_fraction_obstructed", d.get("obstructed_frac"), "Fraction of sky obstructed")
        m("starlink_currently_obstructed", d.get("currently_obstructed"), "Obstructed right now")
        m("starlink_uptime_seconds", d.get("uptime_s"), "Dish uptime")
        m("router_sqm_dl_mbps", r.get("dl_rate_mbps"), "Current CAKE download shaper rate")
        m("router_sqm_ul_mbps", r.get("ul_rate_mbps"), "Current CAKE upload shaper rate")
        last = (STATE["test"].get("last") or {})
        m("speedtest_down_mbps", last.get("down_mbps"), "Last speed test download")
        m("speedtest_up_mbps", last.get("up_mbps"), "Last speed test upload")
        return app.response_class("\n".join(out) + "\n", mimetype="text/plain")

    return app


# ----------------------------------------------------------------------------- cli
def print_diagnosis(dg: dict):
    icon = {"crit": "\033[31m✘\033[0m", "warn": "\033[33m!\033[0m", "info": "\033[36mi\033[0m", "ok": "\033[32m✔\033[0m"}
    print(f"\n\033[1m{dg['verdict']['headline']}\033[0m\n")
    for f in dg["findings"]:
        print(f" {icon[f['level']]} [{f['area']}] {f['title']}")
        print(f"     {f['detail']}")
        if f["fix"] and f["level"] != "ok":
            print(f"     → {f['fix']}")
    print()


def main():
    ap = argparse.ArgumentParser(description="Strikeback Starlink Monitor")
    ap.add_argument("--config", help="path to config.json")
    ap.add_argument("--demo", action="store_true", help="synthetic data, no dish needed")
    ap.add_argument("--check", action="store_true", help="print diagnosis and exit")
    ap.add_argument("--run-test", action="store_true", help="run one speed test and exit")
    ap.add_argument("--port", type=int)
    a = ap.parse_args()

    cfg = load_config(a.config)
    if a.port:
        cfg["port"] = a.port
    if a.demo:
        STATE["demo"] = True
        cfg["db_path"] = str(HERE / "demo.db")
    db = DB(cfg["db_path"])
    dish = DemoDish() if a.demo else DishClient(cfg["dish_target"])
    if a.demo:
        seed_demo(db)

    if a.check or a.run_test:
        s = dish.poll()
        if s:
            STATE["dish"] = s
            store_dish(db, s)
        else:
            STATE["dish_error"] = dish.err
        STATE["router"] = poll_router(cfg)
        if a.run_test:
            r = run_speedtest(cfg, db, "cli")
            print(json.dumps(r, indent=2, default=str))
        if a.check:
            print_diagnosis(diagnose(cfg, db))
        return

    threading.Thread(target=poller, args=(cfg, db, dish), daemon=True).start()
    threading.Thread(target=scheduler, args=(cfg, db), daemon=True).start()
    app = make_app(cfg, db)
    print(f"Starlink Monitor on http://{cfg['listen']}:{cfg['port']}  (demo={a.demo})")
    try:
        from waitress import serve
        serve(app, host=cfg["listen"], port=cfg["port"], threads=8)
    except ImportError:
        app.run(host=cfg["listen"], port=cfg["port"], threaded=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        STOP.set()
        sys.exit(0)
