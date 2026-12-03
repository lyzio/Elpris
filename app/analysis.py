"""
Price-vs-weather analysis.

Raw correlations mostly measure the season and time of day (sunny = summer =
cheap). So each hourly price is first compared with its *normal* price: the mean
of the same hour of day, on the same kind of day (weekday/weekend), within
±BASE_DAYS days (the day itself excluded). That difference is the anomaly, in
öre/kWh; negative means cheaper than usual for that hour and time of year.

Anomalies are then grouped by:
  * wind at 100 m: direction sector × speed band (wind rose), and speed alone
  * sunshine as a share of daylight (not raw hours, which mostly track day
    length), per day, split by season
  * temperature compared with normal for that hour (same ±BASE_DAYS window)
plus a profile of the weather in the cheapest and priciest 10 % of hours.

Weather is the observed/reanalysis value (forecast where the archive isn't out
yet), not the forecast the market saw the day before.
"""
import bisect
import math
import time

import market
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Stockholm")
BASE_DAYS = 14
MIN_BASE = 4                       # min samples for a usable baseline
MIN_CELL = 10                      # cells with fewer hours are flagged as unreliable

SECTORS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
SPEED_BINS = [(0, 4), (4, 7), (7, 10), (10, 13), (13, None)]
SUN_BINS = [(0, .1), (.1, .3), (.3, .5), (.5, .7), (.7, None)]
TEMP_BINS = [(None, -6), (-6, -3), (-3, -1), (-1, 1), (1, 3), (3, 6), (6, None)]
SEASONS = {12: "Winter", 1: "Winter", 2: "Winter", 3: "Spring", 4: "Spring", 5: "Spring",
           6: "Summer", 7: "Summer", 8: "Summer", 9: "Autumn", 10: "Autumn", 11: "Autumn"}
SEASON_ORDER = ["Winter", "Spring", "Summer", "Autumn"]
PRIORITY = {"archive": 2, "forecast": 1}
DE_BINS = [(None, -300), (-300, -100), (-100, 100), (100, 300), (300, None)]      # SEK/MWh (= öre/kWh × 10)
NUCLEAR_BINS = [(0, 500), (500, 1500), (1500, 3000), (3000, None)]               # MW offline

_cache = {}


def _bin(value, bins):
    for i, (lo, hi) in enumerate(bins):
        if (lo is None or value >= lo) and (hi is None or value < hi):
            return i
    return None


def _n(x):
    return f"{x:g}".replace("-", "−")


def _label(lo, hi, unit=""):
    if lo is None:
        return f"< {_n(hi)}{unit}"
    if hi is None:
        return f"≥ {_n(lo)}{unit}"
    if lo < 0:
        return f"{_n(lo)} to {_n(hi)}{unit}"
    return f"{_n(lo)}–{_n(hi)}{unit}"


def _pct_label(lo, hi):
    if hi is None:
        return f"≥ {lo * 100:g}%"
    return f"{lo * 100:g}–{hi * 100:g}%"


class Acc:
    __slots__ = ("n", "s", "ss")

    def __init__(self):
        self.n, self.s, self.ss = 0, 0.0, 0.0

    def add(self, x):
        self.n += 1
        self.s += x
        self.ss += x * x

    def out(self):
        if not self.n:
            return {"n": 0, "mean": None, "se": None, "ok": False}
        mean = self.s / self.n
        var = max(self.ss / self.n - mean * mean, 0.0)
        se = math.sqrt(var / self.n) if self.n > 1 else None
        return {"n": self.n, "mean": round(mean / 10, 2), "se": None if se is None else round(se / 10, 2),
                "ok": self.n >= MIN_CELL}


def _baseline(samples, key_fn):
    """samples: list of (ts, value). Return {ts: value - mean(same key within ±BASE_DAYS, other days)}."""
    groups = {}
    for ts, val in samples:
        loc = datetime.fromtimestamp(ts, TZ)
        groups.setdefault(key_fn(loc), []).append((loc.date().toordinal(), ts, val))
    out = {}
    for rows in groups.values():
        rows.sort()
        days = [r[0] for r in rows]
        prefix = [0.0]
        for r in rows:
            prefix.append(prefix[-1] + r[2])
        for i, (day, ts, val) in enumerate(rows):
            lo = bisect.bisect_left(days, day - BASE_DAYS)
            hi = bisect.bisect_right(days, day + BASE_DAYS)
            same_lo, same_hi = bisect.bisect_left(days, day), bisect.bisect_right(days, day)
            n = (hi - lo) - (same_hi - same_lo)
            if n < MIN_BASE:
                continue
            total = (prefix[hi] - prefix[lo]) - (prefix[same_hi] - prefix[same_lo])
            out[ts] = val - total / n
    return out


def _load(conn, area, since_ts):
    now = int(time.time())
    hourly = {}
    for st, en, price in conn.execute(
        "SELECT start_ts, end_ts, price FROM prices WHERE area=? AND start_ts >= ? AND start_ts < ?",
        (area, since_ts, now),
    ):
        h = hourly.setdefault(st - st % 3600, [0.0, 0])
        dur = max(en - st, 1)
        h[0] += price * dur
        h[1] += dur
    prices = {ts: s / d for ts, (s, d) in hourly.items()}

    weather = {}
    for ts, src, u100, v100, ws100, t2m, sun in conn.execute(
        """SELECT ts, source, u100, v100, ws100, t2m, sunshine FROM weather
           WHERE area=? AND ts >= ? AND ts < ?""",
        (area, since_ts - (BASE_DAYS + 1) * 86400, now),
    ):
        cur = weather.get(ts)
        if cur is None or PRIORITY.get(src, 0) > PRIORITY.get(cur[0], 0):
            weather[ts] = (src, u100, v100, ws100, t2m, sun)

    sun_daily = {}
    for day, src, daylight, sunshine in conn.execute(
        "SELECT day, source, daylight, sunshine FROM sun_daily WHERE area=?", (area,)
    ):
        cur = sun_daily.get(day)
        if daylight and sunshine is not None and (cur is None or PRIORITY.get(src, 0) > PRIORITY.get(cur[0], 0)):
            sun_daily[day] = (src, min(sunshine / daylight, 1.0))
    return prices, weather, {d: v[1] for d, v in sun_daily.items()}


def compute(conn, area, days):
    since_ts = 0 if not days else int(time.time()) - days * 86400
    stamp = conn.execute(
        """SELECT (SELECT MAX(start_ts) FROM prices WHERE area=?), (SELECT MAX(fetched_at) FROM weather WHERE area=?),
                  (SELECT MAX(recent_at) || COALESCE(MIN(oldest_day), '') FROM entsoe_progress)""",
        (area, area),
    ).fetchone()
    key = (area, days, stamp)
    if key in _cache:
        return _cache[key]

    prices, weather, sun_frac = _load(conn, area, since_ts)

    # price anomaly: same hour of day and weekday/weekend, ±BASE_DAYS
    anomaly = _baseline(prices.items(), lambda loc: (loc.hour, loc.weekday() >= 5))
    # temperature anomaly: same hour of day, ±BASE_DAYS
    temp_dev = _baseline([(ts, w[4]) for ts, w in weather.items() if w[4] is not None], lambda loc: loc.hour)

    rose = [[Acc() for _ in SPEED_BINS] for _ in SECTORS]
    speed = [Acc() for _ in SPEED_BINS]
    temp = [Acc() for _ in TEMP_BINS]
    sun = {s: [Acc() for _ in SUN_BINS] for s in SEASON_ORDER}
    day_anom = {}
    rows = []                                             # for the cheapest/priciest profile

    for ts, a in anomaly.items():
        loc = datetime.fromtimestamp(ts, TZ)
        day = loc.date().isoformat()
        d = day_anom.setdefault(day, [0.0, 0])
        d[0] += a
        d[1] += 1

        w = weather.get(ts)
        sector = sbin = None
        if w and w[3] is not None and w[1] is not None:
            sbin = _bin(w[3], SPEED_BINS)
            sector = int(((math.degrees(math.atan2(-w[1], -w[2])) + 360) % 360 + 22.5) // 45) % 8
            rose[sector][sbin].add(a)
            speed[sbin].add(a)
        td = temp_dev.get(ts)
        if td is not None:
            temp[_bin(td, TEMP_BINS)].add(a)
        rows.append((a, w[3] if w else None, sector, td, sun_frac.get(day), loc.weekday() >= 5, w[4] if w else None))

    for day, (s, n) in day_anom.items():
        frac = sun_frac.get(day)
        if frac is None or n < 12:
            continue
        sun[SEASONS[int(day[5:7])]][_bin(frac, SUN_BINS)].add(s / n)

    # weather profile of the cheapest / priciest 10 % of hours vs all hours
    rows.sort(key=lambda r: r[0])
    k = max(len(rows) // 10, 1)

    def profile(sub):
        def mean(i):
            xs = [r[i] for r in sub if r[i] is not None]
            return round(sum(xs) / len(xs), 2) if xs else None
        sectors = [r[2] for r in sub if r[2] is not None]
        counts = [sectors.count(i) for i in range(8)]
        top = max(range(8), key=lambda i: counts[i]) if sectors else None
        return {
            "n": len(sub),
            "anomaly": None if not sub else round(sum(r[0] for r in sub) / len(sub) / 10, 2),
            "ws100": mean(1),
            "temp": mean(6),
            "temp_dev": mean(3),
            "sun_frac": mean(4),
            "weekend": round(sum(1 for r in sub if r[5]) / len(sub), 2) if sub else None,
            "top_sector": None if top is None else SECTORS[top],
            "top_sector_share": None if top is None else round(counts[top] / len(sectors), 2),
            "sectors": [round(c / len(sectors), 3) if sectors else 0 for c in counts],
        }

    drv = drivers(conn, area, anomaly)

    first = min(anomaly) if anomaly else None
    last = max(anomaly) if anomaly else None
    result = {
        "area": area,
        "days": days,
        "hours": len(anomaly),
        "first": None if first is None else datetime.fromtimestamp(first, TZ).date().isoformat(),
        "last": None if last is None else datetime.fromtimestamp(last, TZ).date().isoformat(),
        "avg_price": round(sum(prices[t] for t in anomaly) / len(anomaly) / 10, 2) if anomaly else None,
        "has_weather": any(w[3] is not None for w in weather.values()),
        "base_days": BASE_DAYS,
        "min_cell": MIN_CELL,
        "sectors": SECTORS,
        "speed_bins": [_label(lo, hi, " m/s") for lo, hi in SPEED_BINS],
        "temp_bins": [_label(lo, hi, " °C") for lo, hi in TEMP_BINS],
        "sun_bins": [_pct_label(lo, hi) for lo, hi in SUN_BINS],
        "seasons": SEASON_ORDER,
        "rose": [[c.out() for c in row] for row in rose],
        "speed": [c.out() for c in speed],
        "temp": [c.out() for c in temp],
        "sun": {s: [c.out() for c in sun[s]] for s in SEASON_ORDER},
        "profile": {"cheapest": profile(rows[:k]), "all": profile(rows), "priciest": profile(rows[-k:])},
        "drivers": drv,
    }
    for name in ("cheapest", "all", "priciest"):
        result["profile"][name].update(drv["profile"][name])
    if len(_cache) > 32:
        _cache.clear()
    _cache[key] = result
    return result


def _quintile_bins(values, step):
    """Five bins with about the same number of hours each, edges rounded to `step`."""
    if len(values) < 50:
        return []
    xs = sorted(values)
    edges = []
    for q in (0.2, 0.4, 0.6, 0.8):
        e = round(xs[int(q * (len(xs) - 1))] / step) * step
        if not edges or e > edges[-1]:
            edges.append(e)
    bins, lo = [], None
    for e in edges:
        bins.append((lo, e))
        lo = e
    bins.append((lo, None))
    return bins


def _mw_label(lo, hi):
    f = lambda x: f"{x:,.0f}".replace(",", " ").replace("-", "−")
    if lo is None:
        return f"< {f(hi)}"
    if hi is None:
        return f"≥ {f(lo)}"
    return f"{f(lo)} to {f(hi)}"


def _grouped(anomaly, values, bins):
    accs = [Acc() for _ in bins]
    for ts, a in anomaly.items():
        v = values.get(ts)
        if v is None:
            continue
        i = _bin(v, bins)
        if i is not None:
            accs[i].add(a)
    return [c.out() for c in accs]


def drivers(conn, area, anomaly):
    """Market drivers from ENTSO-E, grouped against the same price anomaly."""
    out = {"available": False, "profile": {"cheapest": {}, "all": {}, "priciest": {}}}
    if not anomaly:
        return out
    s_ts, e_ts = min(anomaly) - (BASE_DAYS + 1) * 86400, max(anomaly) + 3600
    rate = market.fx_lookup(conn)

    # Germany: its own price vs its normal, same method, in SEK/MWh
    de = market.hourly(market.zone_prices_sek(conn, "DE_LU", s_ts, e_ts, rate))
    de_dev = _baseline(de.items(), lambda loc: (loc.hour, loc.weekday() >= 5))
    exp = market.net_export(conn, area, s_ts, e_ts)
    wind = market.summed_hourly(conn, "gen", ["SE1", "SE2", "SE3", "SE4"], market.WIND_PSR, s_ts, e_ts)
    cover = market.outage_coverage_start(conn)
    nuc = {h: v for h, v in market.nuclear_offline(conn, max(s_ts, cover or e_ts), e_ts).items()} if cover else {}

    exp_bins = _quintile_bins([exp[t] for t in anomaly if t in exp], 50)
    wind_bins = _quintile_bins([wind[t] for t in anomaly if t in wind], 100)

    out.update({
        "available": bool(de_dev or exp or wind or nuc),
        "de": {"bins": [_label(None if lo is None else lo / 10, None if hi is None else hi / 10, "") for lo, hi in DE_BINS],
               "cells": _grouped(anomaly, de_dev, DE_BINS), "hours": sum(1 for t in anomaly if t in de_dev)},
        "export": {"bins": [_mw_label(lo, hi) for lo, hi in exp_bins], "cells": _grouped(anomaly, exp, exp_bins),
                   "hours": sum(1 for t in anomaly if t in exp)},
        "wind": {"bins": [_mw_label(lo, hi) for lo, hi in wind_bins], "cells": _grouped(anomaly, wind, wind_bins),
                 "hours": sum(1 for t in anomaly if t in wind)},
        "nuclear": {"bins": [_mw_label(lo, hi) for lo, hi in NUCLEAR_BINS], "cells": _grouped(anomaly, nuc, NUCLEAR_BINS),
                    "hours": sum(1 for t in anomaly if t in nuc)},
    })

    ranked = sorted(anomaly, key=anomaly.get)
    k = max(len(ranked) // 10, 1)
    for name, sub in (("cheapest", ranked[:k]), ("all", ranked), ("priciest", ranked[-k:])):
        def mean(d, scale=1.0, digits=0):
            xs = [d[t] for t in sub if t in d]
            return round(sum(xs) / len(xs) * scale, digits) if xs else None
        out["profile"][name] = {"de_dev": mean(de_dev, 0.1, 1), "net_export": mean(exp), "wind_mw": mean(wind),
                                "nuclear_off": mean(nuc)}

    res = market.reservoirs(conn, int(time.time()) - 4 * 365 * 86400)
    out["reservoir"] = {c: [[datetime.fromtimestamp(ts, TZ).date().isoformat(), v] for ts, v in pts] for c, pts in res.items()}
    return out
