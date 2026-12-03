"""Read helpers for ENTSO-E data (used by the web app and the analysis)."""
import bisect
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Stockholm")
NEIGHBOURS = {"DE_LU": "Germany", "PL": "Poland", "LT": "Lithuania", "DK2": "Denmark E"}
WIND_PSR = ("B18", "B19")


def fx_lookup(conn):
    """Return f(ts) -> SEK per EUR for that local day (or the last business day before it)."""
    rates = conn.execute("SELECT day, sek_per_eur FROM fx ORDER BY day").fetchall()
    days = [r[0] for r in rates]

    def rate(ts):
        if not rates:
            return None
        i = bisect.bisect_right(days, datetime.fromtimestamp(ts, TZ).date().isoformat()) - 1
        return rates[max(i, 0)][1]
    return rate


def zone_prices_sek(conn, zone, start_ts, end_ts, rate=None):
    """[(ts, dur, SEK/MWh)] for a non-Swedish zone, converted with the ECB rate."""
    rate = rate or fx_lookup(conn)
    out = []
    for ts, dur, eur in conn.execute(
        "SELECT ts, dur, value FROM entsoe_series WHERE kind='price' AND zone=? AND sub='' AND ts >= ? AND ts < ?",
        (zone, start_ts, end_ts),
    ):
        r = rate(ts)
        if r is not None:
            out.append((ts, dur, eur * r))
    return out


def hourly(points):
    """[(ts, dur, value)] -> {hour_ts: duration-weighted mean}."""
    acc = {}
    for ts, dur, v in points:
        h = acc.setdefault(ts - ts % 3600, [0.0, 0])
        h[0] += v * dur
        h[1] += dur
    return {h: s / d for h, (s, d) in acc.items() if d}


def summed_hourly(conn, kind, zones, subs, start_ts, end_ts):
    """Sum over zones/subs per timestamp, then mean per hour. e.g. total Swedish wind generation."""
    q = f"""SELECT ts, dur, SUM(value) FROM entsoe_series WHERE kind=? AND ts >= ? AND ts < ?
            AND zone IN ({','.join('?' * len(zones))})
            {f"AND sub IN ({','.join('?' * len(subs))})" if subs else ''}
            GROUP BY ts, dur HAVING COUNT(DISTINCT zone) = ?"""
    # only timestamps where every zone reported, so a missing zone doesn't look like a dip
    rows = conn.execute(q, (kind, start_ts, end_ts, *zones, *(subs or ()), len(zones))).fetchall()
    return hourly(rows)


def net_export(conn, area, start_ts, end_ts):
    """{hour_ts: MW leaving `area` minus MW entering}, over every stored flow pair touching it."""
    pairs = [z for (z,) in conn.execute("SELECT DISTINCT zone FROM entsoe_series WHERE kind='flow'")]
    out_z = [z for z in pairs if z.split(">")[0] == area]
    in_z = [z for z in pairs if z.split(">")[1] == area]
    if not out_z:
        return {}
    res = {}
    for zones, sign in ((out_z, 1), (in_z, -1)):
        for z in zones:
            for h, v in hourly(conn.execute(
                "SELECT ts, dur, value FROM entsoe_series WHERE kind='flow' AND zone=? AND ts >= ? AND ts < ?",
                (z, start_ts, end_ts)).fetchall()).items():
                res[h] = res.get(h, 0.0) + sign * v
    return res


def nuclear_offline(conn, start_ts, end_ts):
    """{hour_ts: MW of Swedish nuclear capacity unavailable}, from ENTSO-E outage reports."""
    rows = conn.execute(
        """SELECT unit, nominal_mw, start_ts, end_ts, avail_mw FROM outages
           WHERE psr='B14' AND end_ts > ? AND start_ts < ? AND nominal_mw IS NOT NULL""",
        (start_ts, end_ts),
    ).fetchall()
    # Callers only use this where outage data has been fetched (outage_coverage_start), so no rows means 0 MW offline.
    # Several documents can cover the same unit and hour; take the largest reduction per unit.
    per_unit = {}
    for unit, nominal, s, e, avail in rows:
        off = max(nominal - avail, 0.0)
        if off <= 0:
            continue
        h = max(s - s % 3600, start_ts - start_ts % 3600)
        while h < min(e, end_ts):
            key = (unit, h)
            if off > per_unit.get(key, 0.0):
                per_unit[key] = off
            h += 3600
    out = {}
    for (_unit, h), off in per_unit.items():
        out[h] = out.get(h, 0.0) + off
    # hours with no reported reduction are 0 MW offline, as long as we have outage data at all
    h = start_ts - start_ts % 3600
    while h < end_ts:
        out.setdefault(h, 0.0)
        h += 3600
    return out


def outage_coverage_start(conn):
    """Unix time from which outage data has been fetched for every outage zone (None if not yet)."""
    rows = conn.execute("SELECT oldest_day FROM entsoe_progress WHERE dataset LIKE 'outage:%'").fetchall()
    days = [r[0] for r in rows if r[0]]
    if not days or len(days) < len(rows):
        return None
    return int(datetime.fromisoformat(max(days)).replace(tzinfo=TZ).timestamp())


def reservoirs(conn, since_ts):
    """Weekly reservoir filling in TWh: {country: [(ts, twh)]}."""
    out = {}
    for zone, ts, v in conn.execute(
        "SELECT zone, ts, value FROM entsoe_series WHERE kind='res' AND ts >= ? ORDER BY ts", (since_ts,)
    ):
        out.setdefault(zone, []).append((ts, round(v / 1e6, 2)))
    return out
