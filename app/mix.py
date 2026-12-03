"""
Generation mix and carbon intensity per bidding zone, from ENTSO-E actual generation (A75) and flows (A11).

Carbon intensity uses lifecycle emission factors (gCO2eq/kWh, IPCC AR5 2014 medians; oil and "other"
as used by Electricity Maps). Two numbers per hour:
  * production   – what the zone's own power plants emit per kWh they produce
  * consumption  – what a kWh used in the zone carries, mixing in imports at the exporting zone's
                   intensity (one level of flow tracing; Swedish neighbours are iterated so SE4 gets
                   SE3's imported mix too)
ENTSO-E publishes actual generation with roughly an hour's delay, so the latest hours may be missing.
"""
from collections import defaultdict

import market

GROUPS = [  # (key, label, colour, psr types)
    ("nuclear", "Nuclear", "#8E6CC0", ("B14",)),
    ("hydro", "Hydro", "#3F7CAC", ("B10", "B11", "B12")),
    ("wind", "Wind", "#58B6C0", ("B18", "B19")),
    ("solar", "Solar", "#F2C14E", ("B16",)),
    ("bio", "Bio & waste", "#7A9E4F", ("B01", "B17")),
    ("gas", "Gas", "#E07A5F", ("B04",)),
    ("coal", "Coal & lignite", "#5B4B49", ("B02", "B03", "B05")),
    ("oil", "Oil", "#9C6644", ("B06", "B07", "B08")),
    ("other", "Other", "#A0A4A8", ("B09", "B13", "B15", "B20")),
]
PSR_GROUP = {psr: key for key, _l, _c, psrs in GROUPS for psr in psrs}

EF = {  # gCO2eq/kWh lifecycle
    "B01": 230, "B02": 820, "B03": 820, "B04": 490, "B05": 820, "B06": 650, "B07": 650, "B08": 650,
    "B09": 38, "B10": 24, "B11": 24, "B12": 24, "B13": 24, "B14": 12, "B15": 30, "B16": 45, "B17": 240,
    "B18": 12, "B19": 11, "B20": 700,
}


def generation(conn, zones, start_ts, end_ts):
    """{zone: {hour_ts: {psr: MW}}} (sub-hour values averaged into the hour)."""
    out = defaultdict(lambda: defaultdict(dict))
    acc = defaultdict(lambda: [0.0, 0])
    q = f"""SELECT zone, sub, ts, dur, value FROM entsoe_series
            WHERE kind='gen' AND ts >= ? AND ts < ? AND zone IN ({','.join('?' * len(zones))})"""
    for z, psr, ts, dur, v in conn.execute(q, (start_ts, end_ts, *zones)):
        a = acc[(z, psr, ts - ts % 3600)]
        a[0] += v * dur
        a[1] += dur
    for (z, psr, h), (s, d) in acc.items():
        if d:
            out[z][h][psr] = s / d
    return out


def production_intensity(gen_hour: dict):
    total = sum(v for v in gen_hour.values() if v > 0)
    if total <= 0:
        return None
    return sum(max(v, 0) * EF.get(psr, 700) for psr, v in gen_hour.items()) / total


def flows(conn, start_ts, end_ts):
    """{(src, dst): {hour_ts: MW}} for every stored direction."""
    out = defaultdict(dict)
    for z, ts, dur, v in conn.execute(
        "SELECT zone, ts, dur, value FROM entsoe_series WHERE kind='flow' AND ts >= ? AND ts < ?", (start_ts, end_ts)
    ):
        src, dst = z.split(">")
        out[(src, dst)].setdefault(ts - ts % 3600, []).append((v, dur))
    return {k: {h: sum(v * d for v, d in pts) / sum(d for _v, d in pts) for h, pts in hours.items()} for k, hours in out.items()}


def intensity(conn, zones, start_ts, end_ts):
    """{zone: {hour_ts: {"production": g, "consumption": g}}} for the requested (Swedish) zones."""
    all_zones = [z for (z,) in conn.execute("SELECT DISTINCT zone FROM entsoe_series WHERE kind='gen'")]
    gen = generation(conn, all_zones, start_ts, end_ts)
    prod = {z: {h: production_intensity(g) for h, g in hours.items()} for z, hours in gen.items()}
    fl = flows(conn, start_ts, end_ts)
    imports = defaultdict(list)                             # dst -> [(src, {h: MW})]
    for (src, dst), hours in fl.items():
        imports[dst].append((src, hours))

    out = {}
    # always trace all Swedish zones together, so e.g. SE4 imports SE3's consumed (not just produced) mix
    calc = list(dict.fromkeys(list(zones) + [z for z in ("SE1", "SE2", "SE3", "SE4") if z in gen]))
    cons = {z: dict(prod.get(z, {})) for z in calc}
    for _ in range(3):                                      # let Swedish zones pass imported mix on to each other
        new = {}
        for z in calc:
            res = {}
            for h, g in gen.get(z, {}).items():
                own = sum(v for v in g.values() if v > 0)
                p = prod[z][h]
                if p is None:
                    continue
                num, den = own * p, own
                for src, hours in imports.get(z, []):
                    mw = hours.get(h)
                    if not mw or mw <= 0:
                        continue
                    ci = cons.get(src, {}).get(h) if src in cons else prod.get(src, {}).get(h)
                    if ci is None:
                        continue                                # unknown source: leave it out rather than guess
                    num += mw * ci
                    den += mw
                res[h] = num / den if den else p
            new[z] = res
        cons = new
    for z in zones:
        out[z] = {h: {"production": prod.get(z, {}).get(h), "consumption": cons.get(z, {}).get(h)} for h in gen.get(z, {})}
    return out


def latest_consumption(conn, zone, now_ts, lookback_h=4):
    """(hour_ts, g) of the most recent hour with a consumption intensity, or None."""
    start = now_ts - lookback_h * 3600
    res = intensity(conn, [zone], start - start % 3600, now_ts + 3600).get(zone, {})
    hours = sorted((h, v["consumption"]) for h, v in res.items() if v["consumption"] is not None and h <= now_ts)
    return hours[-1] if hours else None


def bucket_mix(conn, zones, start_ts, end_ts, keys, key_fn):
    """Average MW per group per bucket, summed over `zones`, plus average intensities.

    Returns {"groups": [{key,label,color,mw:[...]}], "production": [...], "consumption": [...]}.
    """
    from datetime import datetime
    gen = generation(conn, zones, start_ts, end_ts)
    inten = intensity(conn, zones, start_ts, end_ts)
    hours = sorted({h for z in zones for h in gen.get(z, {})})
    # only hours where every requested zone reported
    hours = [h for h in hours if all(h in gen.get(z, {}) for z in zones)]
    sums = defaultdict(lambda: defaultdict(float))
    counts = defaultdict(int)
    ci = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])          # prod num, prod den(MW), cons num, cons den
    for h in hours:
        k = key_fn(h, datetime.fromtimestamp(h, market.TZ))
        counts[k] += 1
        for z in zones:
            g = gen[z][h]
            mw = sum(v for v in g.values() if v > 0)
            for psr, v in g.items():
                sums[k][PSR_GROUP.get(psr, "other")] += max(v, 0)
            iv = inten.get(z, {}).get(h) or {}
            if iv.get("production") is not None:
                ci[k][0] += iv["production"] * mw
                ci[k][1] += mw
            if iv.get("consumption") is not None:
                ci[k][2] += iv["consumption"] * mw
                ci[k][3] += mw
    groups = []
    for key, label, color, _ in GROUPS:
        series = [round(sums[k][key] / counts[k]) if counts.get(k) else None for k, _l in keys]
        if any(v for v in series if v):
            groups.append({"key": key, "label": label, "color": color, "mw": series})
    return {
        "groups": groups,
        "production": [round(ci[k][0] / ci[k][1]) if ci[k][1] else None for k, _l in keys],
        "consumption": [round(ci[k][2] / ci[k][3]) if ci[k][3] else None for k, _l in keys],
    }
