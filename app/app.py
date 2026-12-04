"""Elpris web app: prices, analysis and the private charging page."""
import math
import os
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from flask import Flask, abort, g, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

import analysis
import charging_web
import mapdata
import mix
import market
from db import connect

TZ = ZoneInfo("Europe/Stockholm")
CURRENCY = os.environ.get("CURRENCY", "SEK").upper()
UNIT = {"SEK": "öre/kWh", "NOK": "øre/kWh", "DKK": "øre/kWh", "EUR": "c/kWh"}.get(CURRENCY, f"{CURRENCY}/100 kWh")

AREA_COLORS = {"SE1": "#F2828D", "SE2": "#FDFBD4", "SE3": "#FCD0BA", "SE4": "#8FB9A8"}
AREAS = [a.strip().upper() for a in os.environ.get("AREAS", "SE1,SE2,SE3,SE4").split(",") if a.strip()]
DEFAULT_AREA = os.environ.get("DEFAULT_AREA", "").strip().upper()
DEFAULT_AREA = DEFAULT_AREA if DEFAULT_AREA in AREAS else ("SE3" if "SE3" in AREAS else AREAS[0])

VIEWS = ("hourly", "quarter", "daily", "weekly", "monthly")

app = Flask(__name__)
# Caddy (on the host) is the only client and sets X-Forwarded-For/-Proto; needed for the PIN lockout per IP.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def midnight(d: date) -> datetime:
    return datetime.combine(d, dtime.min, tzinfo=TZ)


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def layout(view: str, anchor: date):
    """Return (start, end, [(key, label)], key_fn) for a view ending at `anchor`."""
    if view in ("hourly", "quarter"):
        start, end = midnight(anchor), midnight(anchor + timedelta(days=1))
        step = 3600 if view == "hourly" else 900
        keys, t = [], int(start.timestamp())
        while t < int(end.timestamp()):                       # 23/25 h on DST days
            keys.append((t, datetime.fromtimestamp(t, TZ).strftime("%H:%M")))
            t += step
        return start, end, keys, lambda ts, _local: ts - ts % step

    if view == "daily":
        first = anchor - timedelta(days=29)
        days = [first + timedelta(days=i) for i in range(30)]
        keys = [(d.isoformat(), d.strftime("%a %d/%m")) for d in days]
        return midnight(first), midnight(anchor + timedelta(days=1)), keys, lambda _ts, loc: loc.date().isoformat()

    if view == "weekly":
        monday = anchor - timedelta(days=anchor.weekday())
        first = monday - timedelta(weeks=11)
        keys = []
        for i in range(12):
            y, w, _ = (first + timedelta(weeks=i)).isocalendar()
            keys.append((f"{y}-W{w:02d}", f"W{w} {y}"))

        def week_key(_ts, loc):
            y, w, _ = loc.isocalendar()
            return f"{y}-W{w:02d}"

        return midnight(first), midnight(monday + timedelta(weeks=1)), keys, week_key

    # monthly
    first = add_months(anchor.replace(day=1), -11)
    months = [add_months(first, i) for i in range(12)]
    keys = [(m.strftime("%Y-%m"), m.strftime("%b %Y")) for m in months]
    end = add_months(anchor.replace(day=1), 1)
    return midnight(first), midnight(end), keys, lambda _ts, loc: loc.strftime("%Y-%m")


def to_unit(v):
    return None if v is None else round(v / 10, 2)   # per MWh -> per kWh in 1/100 currency


@app.route("/")
def index():
    return render_template("index.html", areas={a: AREA_COLORS.get(a, "#cccccc") for a in AREAS}, unit=UNIT,
                           default_area=DEFAULT_AREA)


@app.route("/api/prices")
def api_prices():
    view = request.args.get("view", "hourly")
    if view not in VIEWS:
        abort(400, "unknown view")
    try:
        anchor = date.fromisoformat(request.args.get("date") or datetime.now(TZ).date().isoformat())
    except ValueError:
        abort(400, "bad date")

    start, end, keys, key_fn = layout(view, anchor)
    rows = db().execute(
        "SELECT area, start_ts, end_ts, price FROM prices WHERE start_ts >= ? AND start_ts < ?",
        (int(start.timestamp()), int(end.timestamp())),
    )

    buckets = {}   # (area, key) -> [weighted sum, duration, min, max]
    totals = {}    # area        -> same, over the whole range
    hourly = {}    # (area, hour_ts) -> [weighted sum, duration], for correlation
    for area, st, en, price in rows:
        if area not in AREAS:
            continue
        dur = max(en - st, 1)
        h = hourly.setdefault((area, st - st % 3600), [0.0, 0])
        h[0] += price * dur
        h[1] += dur
        k = key_fn(st, datetime.fromtimestamp(st, TZ))
        for acc_key, acc in (((area, k), buckets), (area, totals)):
            b = acc.get(acc_key)
            if b is None:
                acc[acc_key] = [price * dur, dur, price, price]
            else:
                b[0] += price * dur
                b[1] += dur
                b[2] = min(b[2], price)
                b[3] = max(b[3], price)

    wx = weather_series(view, anchor, start, end, keys, key_fn)

    # daily average price per area, for the price-vs-sunshine correlation
    daily_price = {}
    for (area, hts), (psum, pdur) in hourly.items():
        d = daily_price.setdefault((area, datetime.fromtimestamp(hts, TZ).date().isoformat()), [0.0, 0])
        d[0] += psum
        d[1] += pdur

    areas = {}
    for area in AREAS:
        avg, lo, hi = [], [], []
        for k, _label in keys:
            b = buckets.get((area, k))
            avg.append(to_unit(b[0] / b[1]) if b else None)
            lo.append(to_unit(b[2]) if b else None)
            hi.append(to_unit(b[3]) if b else None)
        t = totals.get(area)
        w = wx["areas"].get(area, {})
        sun_hourly = w.get("sun_hourly", {})
        if view in ("hourly", "quarter"):
            rise, sset = (w.get("sun_info") or {}).get("sunrise"), (w.get("sun_info") or {}).get("sunset")
            sun_pairs = [(hourly[(area, ts)][0] / hourly[(area, ts)][1], sec)
                         for ts, sec in sun_hourly.items()
                         if (area, ts) in hourly and rise and sset and rise <= ts + 1800 <= sset]
            sun_r = pearson(sun_pairs, min_n=6, unit="h")
        else:
            sun_r = pearson([(daily_price[(area, day)][0] / daily_price[(area, day)][1], sec)
                             for day, sec in w.get("sun_daily", {}).items() if (area, day) in daily_price],
                            min_n=7, unit="d")
        areas[area] = {
            "color": AREA_COLORS.get(area, "#cccccc"),
            "avg": avg,
            "min": lo,
            "max": hi,
            "period_avg": to_unit(t[0] / t[1]) if t else None,
            "period_min": to_unit(t[2]) if t else None,
            "period_max": to_unit(t[3]) if t else None,
            "wind_speed": w.get("speed", [None] * len(keys)),
            "wind_dir": w.get("dir", [None] * len(keys)),
            "wind_r": pearson(
                [(hourly[(area, ts)][0] / hourly[(area, ts)][1], spd)
                 for ts, spd in w.get("wind_hourly", {}).items() if (area, ts) in hourly]
            ),
            "sun": w.get("sun", [None] * len(keys)),          # hourly views: min/h, other views: h/day
            "sun_info": w.get("sun_info"),
            "sun_r": sun_r,
        }

    # neighbouring zones from ENTSO-E, converted to SEK with the ECB rate
    neighbours = {}
    rate = market.fx_lookup(db())
    for zone, name in market.NEIGHBOURS.items():
        acc = {}
        for st, dur, price in market.zone_prices_sek(db(), zone, int(start.timestamp()), int(end.timestamp()), rate):
            b = acc.setdefault(key_fn(st, datetime.fromtimestamp(st, TZ)), [0.0, 0])
            b[0] += price * dur
            b[1] += dur
        if acc:
            tot = [sum(b[0] for b in acc.values()), sum(b[1] for b in acc.values())]
            neighbours[zone] = {"name": name, "avg": [to_unit(acc[k][0] / acc[k][1]) if k in acc else None for k, _ in keys],
                                "period_avg": to_unit(tot[0] / tot[1])}

    return jsonify(
        neighbours=neighbours,
        view=view,
        date=anchor.isoformat(),
        start=start.isoformat(),
        end=end.isoformat(),
        unit=UNIT,
        currency=CURRENCY,
        labels=[label for _k, label in keys],
        areas=areas,
        has_data=bool(totals),
        has_wind=wx["has_wind"],
        has_sun=wx["has_sun"],
        sun_unit="min/h" if view in ("hourly", "quarter") else "h/day",
    )


PRIORITY = {"archive": 2, "forecast": 1}   # reanalysis wins over forecast when both exist


def _best(rows, key_len):
    best = {}
    for r in rows:
        k, src = r[:key_len], r[key_len]
        cur = best.get(k)
        if cur is None or PRIORITY.get(src, 0) > PRIORITY.get(cur[key_len], 0):
            best[k] = r
    return best


def weather_series(view, anchor, start, end, keys, key_fn):
    conn = db()
    s_ts, e_ts = int(start.timestamp()), int(end.timestamp())
    hourly_rows = _best(conn.execute(
        "SELECT area, ts, source, u, v, sunshine FROM weather WHERE ts >= ? AND ts < ?", (s_ts, e_ts)), 2)
    daily_rows = _best(conn.execute(
        "SELECT area, day, source, sunrise, sunset, daylight, sunshine FROM sun_daily WHERE day >= ? AND day < ?",
        (start.date().isoformat(), end.date().isoformat())), 2)

    hourly_view = view in ("hourly", "quarter")
    acc, out = {}, {a: {"wind_hourly": {}, "sun_hourly": {}, "sun_daily": {}} for a in AREAS}
    has_wind = has_sun = False
    for (area, ts), (_a, _t, _src, u, v, sun) in hourly_rows.items():
        if area not in out:
            continue
        b = acc.setdefault((area, key_fn(ts, datetime.fromtimestamp(ts, TZ))), [0.0, 0.0, 0.0, 0, 0.0, 0])
        if u is not None and v is not None:
            spd = math.hypot(u, v)
            out[area]["wind_hourly"][ts - ts % 3600] = spd
            b[0] += u
            b[1] += v
            b[2] += spd
            b[3] += 1
            has_wind = True
        if sun is not None:
            out[area]["sun_hourly"][ts - ts % 3600] = sun
            b[4] += sun
            b[5] += 1
            has_sun = True

    sun_acc = {}
    for (area, day), (_a, _d, _src, rise, sset, daylight, sunshine) in daily_rows.items():
        if area not in out:
            continue
        if sunshine is not None:
            out[area]["sun_daily"][day] = sunshine
        loc = datetime.combine(date.fromisoformat(day), dtime(12), tzinfo=TZ)
        b = sun_acc.setdefault((area, key_fn(int(loc.timestamp()), loc)), [0.0, 0.0, 0])
        b[0] += sunshine or 0
        b[1] += daylight or 0
        b[2] += 1
        if day == anchor.isoformat():
            out[area]["sun_info"] = {"sunrise": rise, "sunset": sset,
                                     "daylight_h": None if daylight is None else round(daylight / 3600, 1),
                                     "sunshine_h": None if sunshine is None else round(sunshine / 3600, 1)}
        has_sun = True

    for area in AREAS:
        sp, dr, sn = [], [], []
        tot = [0.0, 0.0, 0]
        for k, _label in keys:
            b = acc.get((area, k))
            if b and b[3]:
                mu, mv = b[0] / b[3], b[1] / b[3]
                sp.append(round(b[2] / b[3], 1))
                dr.append(round((math.degrees(math.atan2(-mu, -mv)) + 360) % 360))   # where the wind comes FROM
            else:
                sp.append(None)
                dr.append(None)
            if hourly_view:
                sn.append(round(b[4] / b[5] / 60) if b and b[5] else None)           # minutes of sunshine per hour
            else:
                sb = sun_acc.get((area, k))
                sn.append(round(sb[0] / sb[2] / 3600, 1) if sb else None)           # hours of sunshine per day
                if sb:
                    tot[0] += sb[0]
                    tot[1] += sb[1]
                    tot[2] += sb[2]
        out[area].update(speed=sp, dir=dr, sun=sn)
        if not hourly_view and tot[2]:
            out[area]["sun_info"] = {"sunshine_h": round(tot[0] / tot[2] / 3600, 1),
                                     "daylight_h": round(tot[1] / tot[2] / 3600, 1)}
    return {"areas": out, "has_wind": has_wind, "has_sun": has_sun}


def pearson(pairs, min_n=12, unit="h"):
    n = len(pairs)
    if n < min_n:
        return None
    mx = sum(p for p, _ in pairs) / n
    my = sum(w for _, w in pairs) / n
    sxy = sum((p - mx) * (w - my) for p, w in pairs)
    sxx = sum((p - mx) ** 2 for p, _ in pairs)
    syy = sum((w - my) ** 2 for _, w in pairs)
    if sxx == 0 or syy == 0:
        return None
    return {"r": round(sxy / math.sqrt(sxx * syy), 2), "n": n, "unit": unit}


@app.route("/analysis")
def analysis_page():
    return render_template("analysis.html", areas={a: AREA_COLORS.get(a, "#cccccc") for a in AREAS}, unit=UNIT,
                           default_area=DEFAULT_AREA)


@app.route("/api/analysis")
def api_analysis():
    area = request.args.get("area", AREAS[0]).upper()
    if area not in AREAS:
        abort(400, "unknown area")
    try:
        days = int(request.args.get("days", "0"))
    except ValueError:
        abort(400, "bad days")
    return jsonify(analysis.compute(db(), area, max(days, 0)))


@app.route("/api/mix")
def api_mix():
    """Generation mix and CO2 intensity for the same buckets as /api/prices. zone=SE (all of Sweden) or SE1..SE4."""
    view = request.args.get("view", "hourly")
    if view not in VIEWS:
        abort(400, "unknown view")
    zone = request.args.get("zone", "SE")
    zones = [a for a in AREAS if a.startswith("SE")] if zone == "SE" else [zone]
    if not zones or any(z not in AREAS for z in zones):
        abort(400, "unknown zone")
    try:
        anchor = date.fromisoformat(request.args.get("date") or datetime.now(TZ).date().isoformat())
    except ValueError:
        abort(400, "bad date")
    if view == "quarter":
        view = "hourly"                                  # generation is hourly
    start, end, keys, key_fn = layout(view, anchor)
    data = mix.bucket_mix(db(), zones, int(start.timestamp()), int(end.timestamp()), keys, key_fn)
    return jsonify(zone=zone, view=view, labels=[l for _k, l in keys], **data)


def forecast_payload(conn, zone, convert=None):
    """Known prices for today/tomorrow + the stored forecast after that. convert: SEK/MWh -> display unit."""
    import json
    convert = convert or (lambda v: round(v / 10, 1))
    today = datetime.now(TZ).date()
    start = datetime.combine(today, datetime.min.time(), tzinfo=TZ)
    rows = conn.execute("SELECT start_ts, end_ts - start_ts, price FROM prices WHERE area=? AND start_ts >= ?",
                        (zone, int(start.timestamp()))).fetchall()
    known = sorted(market.hourly(rows).items())
    fc = conn.execute("SELECT ts, p10, p50, p90, issued_at FROM price_forecast WHERE area=? AND ts > ? ORDER BY ts",
                      (zone, known[-1][0] if known else 0)).fetchall()
    ev = conn.execute("SELECT metrics, message, updated FROM forecast_eval WHERE area=?", (zone,)).fetchone()
    days = {}
    for ts, lo, mid, hi, _i in fc:
        d = datetime.fromtimestamp(ts, TZ).date().isoformat()
        b = days.setdefault(d, [[], [], []])
        b[0].append(lo)
        b[1].append(mid)
        b[2].append(hi)
    label = lambda ts: datetime.fromtimestamp(ts, TZ).strftime("%a %H:%M")
    return {
        "zone": zone,
        "known": [{"ts": ts, "label": label(ts), "v": convert(v)} for ts, v in known],
        "forecast": [{"ts": ts, "label": label(ts), "p10": convert(lo), "p50": convert(mid), "p90": convert(hi)} for ts, lo, mid, hi, _ in fc],
        "days": [{"date": d, "p10": convert(sum(b[0]) / len(b[0])), "p50": convert(sum(b[1]) / len(b[1])),
                  "p90": convert(sum(b[2]) / len(b[2])), "hours": len(b[1])} for d, b in sorted(days.items())],
        "issued_at": fc[0][4] if fc else None,
        "eval": json.loads(ev[0]) if ev and ev[0] else None,
        "message": ev[1] if ev else "The forecast service hasn't run yet.",
    }


@app.route("/api/forecast")
def api_forecast():
    zone = request.args.get("zone", AREAS[0])
    if zone not in AREAS:
        abort(400, "unknown zone")
    return jsonify({**forecast_payload(db(), zone), "unit": UNIT})


@app.route("/api/forecast/history")
def api_forecast_history():
    """How close saved forecasts came: stats per days ahead, and actual vs forecast made N days before."""
    import forecast
    zone = request.args.get("zone", AREAS[0])
    if zone not in AREAS:
        abort(400, "unknown zone")
    days = min(max(int(request.args.get("days", "30")), 1), 730)
    now = datetime.now(TZ)
    start = now - timedelta(days=days)
    # score every hour that has a real price – tomorrow's day-ahead prices included, so a saved forecast can be checked from ~13:00
    end = datetime.combine(now.date() + timedelta(days=2), datetime.min.time(), tzinfo=TZ)
    stats, pairs, actual = forecast.accuracy(db(), zone, int(start.timestamp()), int(end.timestamp()))
    aheads = [s["days_ahead"] for s in stats]
    ahead = int(request.args.get("ahead") or (aheads[0] if aheads else 2))
    fc = {ts: (lo, mid, hi, issued) for ts, a_, lo, mid, hi, _act, issued in pairs if a_ == ahead}
    first = min(fc) if fc else None
    series = []
    for ts in sorted(actual):
        if first is None or ts < first - 86400:
            continue
        f = fc.get(ts)
        series.append({"ts": ts, "label": datetime.fromtimestamp(ts, TZ).strftime("%a %d/%m %H:%M"),
                       "actual": round(actual[ts] / 10, 1),
                       "p10": round(f[0] / 10, 1) if f else None, "p50": round(f[1] / 10, 1) if f else None,
                       "p90": round(f[2] / 10, 1) if f else None, "issued": f[3] if f else None})
    first_saved = db().execute("SELECT MIN(issued_day) FROM forecast_history WHERE area=?", (zone,)).fetchone()[0]
    return jsonify(zone=zone, days=days, ahead=ahead, stats=stats, series=series, first_saved=first_saved, unit=UNIT)


@app.route("/map")
def map_page():
    return render_template("map.html", unit=UNIT)


@app.route("/api/map/day")
def api_map_day():
    try:
        d = date.fromisoformat(request.args.get("date") or datetime.now(TZ).date().isoformat())
    except ValueError:
        abort(400, "bad date")
    return jsonify(mapdata.day(db(), d))


@app.route("/api/map/smhi")
def api_map_smhi():
    kind = request.args.get("kind", "wind")
    if kind not in ("wind", "temp"):
        abort(400, "kind must be wind or temp")
    try:
        return jsonify(stations=mapdata.smhi(kind), source="SMHI open data, latest hour")
    except Exception as exc:                          # noqa: BLE001 - shown on the map, not fatal
        return jsonify(stations=[], error=f"SMHI unavailable: {exc}"[:300]), 502


@app.route("/api/status")
def api_status():
    conn = db()
    count, first, last = conn.execute("SELECT COUNT(*), MIN(start_ts), MAX(end_ts) FROM prices").fetchone()
    last_fetch = conn.execute(
        "SELECT delivery_date, status, fetched_at FROM fetch_log ORDER BY fetched_at DESC LIMIT 1"
    ).fetchone()
    by_status = dict(conn.execute("SELECT status, COUNT(*) FROM fetch_log GROUP BY status").fetchall())

    def iso(ts):
        return datetime.fromtimestamp(ts, TZ).isoformat() if ts else None

    return jsonify(
        prices=count,
        first=iso(first),
        last=iso(last),
        days=by_status,
        last_fetch=(
            {"date": last_fetch[0], "status": last_fetch[1], "at": iso(last_fetch[2])} if last_fetch else None
        ),
    )


charging_web.setup(app, db, AREAS, UNIT)


@app.route("/healthz")
def healthz():
    db().execute("SELECT 1")
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=True)
