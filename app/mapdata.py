"""Data for the map page: one day, hour by hour, plus live SMHI station observations."""
import logging
import math
import threading
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import requests

import market
from version import USER_AGENT

TZ = ZoneInfo("Europe/Stockholm")
SE_ZONES = ["SE1", "SE2", "SE3", "SE4"]
MAP_ZONES = SE_ZONES + ["NO1", "NO2", "NO3", "NO4", "NO5", "FI", "DK1", "DK2", "DE_LU", "PL", "LT", "LV", "EE"]
PRIORITY = {"archive": 2, "forecast": 1}
log = logging.getLogger("map")


def _hours(d: date):
    t = datetime.combine(d, dtime.min, tzinfo=TZ)
    end = datetime.combine(d + timedelta(days=1), dtime.min, tzinfo=TZ)
    out = []
    while t < end:
        out.append(int(t.timestamp()))
        t = datetime.fromtimestamp(out[-1] + 3600, TZ)
    return out


def _series(hourly: dict, hours, scale=1.0, digits=1):
    return [None if hourly.get(h) is None else round(hourly[h] * scale, digits) for h in hours]


def day(conn, d: date):
    hours = _hours(d)
    s_ts, e_ts = hours[0], hours[-1] + 3600
    rate = market.fx_lookup(conn)

    prices = {}
    for z in SE_ZONES:
        rows = conn.execute("SELECT start_ts, end_ts - start_ts, price FROM prices WHERE area=? AND start_ts >= ? AND start_ts < ?",
                            (z, s_ts, e_ts)).fetchall()
        prices[z] = _series(market.hourly(rows), hours, 0.1, 1)          # SEK/MWh -> öre/kWh
    for z in MAP_ZONES:
        if z not in prices:
            prices[z] = _series(market.hourly(market.zone_prices_sek(conn, z, s_ts, e_ts, rate)), hours, 0.1, 1)

    # net flow per stored pair, positive = from -> to
    flows = []
    pairs = {tuple(z.split(">")) for (z,) in conn.execute("SELECT DISTINCT zone FROM entsoe_series WHERE kind='flow'")}
    seen = set()
    for a, b in sorted(pairs):
        if (b, a) in seen or (a, b) in seen:
            continue
        seen.add((a, b))
        fwd = market.hourly(conn.execute("SELECT ts, dur, value FROM entsoe_series WHERE kind='flow' AND zone=? AND ts >= ? AND ts < ?",
                                         (f"{a}>{b}", s_ts, e_ts)).fetchall())
        back = market.hourly(conn.execute("SELECT ts, dur, value FROM entsoe_series WHERE kind='flow' AND zone=? AND ts >= ? AND ts < ?",
                                          (f"{b}>{a}", s_ts, e_ts)).fetchall())
        if not fwd and not back:
            continue
        net = [None if (h not in fwd and h not in back) else round(fwd.get(h, 0) - back.get(h, 0)) for h in hours]
        flows.append({"from": a, "to": b, "mw": net})

    wind, load = {}, {}
    for z in SE_ZONES:
        wind[z] = _series(market.summed_hourly(conn, "gen", [z], market.WIND_PSR, s_ts, e_ts), hours, 1, 0)
        load[z] = _series(market.hourly(conn.execute(
            "SELECT ts, dur, value FROM entsoe_series WHERE kind='load' AND zone=? AND ts >= ? AND ts < ?", (z, s_ts, e_ts)).fetchall()),
            hours, 1, 0)

    cover = market.outage_coverage_start(conn)
    nuclear = _series(market.nuclear_offline(conn, s_ts, e_ts), hours, 1, 0) if cover is not None and cover <= s_ts else [None] * len(hours)

    # our own weather points (average per zone), wind at 100 m
    best = {}
    for z, ts, src, u, v, ws in conn.execute(
        "SELECT area, ts, source, u100, v100, ws100 FROM weather WHERE ts >= ? AND ts < ?", (s_ts, e_ts)
    ):
        cur = best.get((z, ts))
        if ws is not None and (cur is None or PRIORITY.get(src, 0) > PRIORITY.get(cur[0], 0)):
            best[(z, ts)] = (src, u, v, ws)
    weather = {}
    for z in SE_ZONES:
        sp, dr = [], []
        for h in hours:
            b = best.get((z, h))
            sp.append(round(b[3], 1) if b else None)
            dr.append(round((math.degrees(math.atan2(-b[1], -b[2])) + 360) % 360) if b and b[1] is not None else None)
        weather[z] = {"ws100": sp, "dir": dr}

    now = int(time.time())
    return {
        "date": d.isoformat(),
        "hours": [datetime.fromtimestamp(h, TZ).strftime("%H:%M") for h in hours],
        "now_index": next((i for i, h in enumerate(hours) if h <= now < h + 3600), None),
        "prices": prices, "flows": flows, "wind": wind, "load": load, "nuclear_off": nuclear, "weather": weather,
    }


# ---------------- SMHI live observations ----------------

SMHI_URL = "https://opendata-download-metobs.smhi.se/api/version/1.0/parameter/{p}/station-set/all/period/latest-hour/data.json"
SMHI_PARAMS = {"temp": 1, "wind_dir": 3, "wind": 4}
_cache, _lock = {}, threading.Lock()


def _smhi(param: int):
    with _lock:
        hit = _cache.get(param)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
    r = requests.get(SMHI_URL.format(p=param), timeout=15, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    out = {}
    data = r.json()
    stations = data.get("station") or [x for x in data.get("value") or [] if isinstance(x, dict) and "latitude" in x]
    for st in stations:
        vals = st.get("value") or []
        if not vals:
            continue
        last = vals[-1]
        try:
            v = float(last.get("value"))
        except (TypeError, ValueError):
            continue
        lat, lon = st.get("latitude"), st.get("longitude")
        if lat is None or lon is None:
            continue
        out[str(st.get("key"))] = {"name": st.get("name"), "lat": lat, "lon": lon, "value": v,
                                   "time": int(last.get("date", 0)) // 1000, "quality": last.get("quality")}
    with _lock:
        _cache[param] = (time.time(), out)
    return out


def smhi(kind: str):
    """kind = wind | temp -> list of stations with the latest hourly value."""
    if kind == "temp":
        st = _smhi(SMHI_PARAMS["temp"])
        return [{"key": k, **v} for k, v in st.items()]
    speed = _smhi(SMHI_PARAMS["wind"])
    try:
        direction = _smhi(SMHI_PARAMS["wind_dir"])
    except requests.RequestException:
        direction = {}
    return [{"key": k, **v, "dir": direction.get(k, {}).get("value")} for k, v in speed.items()]
