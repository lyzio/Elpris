#!/usr/bin/env python3
"""
Weather retriever (Open-Meteo, free, no key) -> SQLite.

Each bidding area is represented by a few points, chosen to cover where the
wind farms and the people (heating demand) are. Values are averaged across the
points before storing:
  * hourly: wind at 10 m and 100 m (hub height), gusts, temperature at 2 m and sunshine minutes
  * daily:  sunrise, sunset, daylight duration and sunshine duration

Two endpoints:
  * archive  (archive-api.open-meteo.com): reanalysis history back BACKFILL_DAYS.
    The newest ~5 days come back empty until published, so they're skipped.
  * forecast (api.open-meteo.com): the past 7 days plus the next 9 (used by the price forecast).
The web app prefers archive values over forecast values when it has both.

Override points with e.g.  WEATHER_POINTS_SE3="58.40,13.00;59.33,18.07"

Usage
-----
    python weather_retriever.py           # run forever
    python weather_retriever.py --once    # one forecast + one archive pass, then exit
"""
import argparse
import logging
import math
import os
import signal
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from db import connect
from version import USER_AGENT

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TZ_NAME = "Europe/Stockholm"
TZ = ZoneInfo(TZ_NAME)

AREAS = [a.strip().upper() for a in os.environ.get("AREAS", "SE1,SE2,SE3,SE4").split(",") if a.strip()]
DEFAULT_POINTS = {
    "SE1": [(65.58, 22.15), (65.30, 20.60), (67.86, 20.23)],   # Luleå, Markbygden (Piteå), Kiruna
    "SE2": [(62.39, 17.31), (63.18, 14.64), (64.20, 18.50)],   # Sundsvall, Jämtland wind, Västerbotten inland
    "SE3": [(58.40, 13.00), (59.33, 18.07), (57.71, 11.97), (60.67, 17.14)],  # Vänern, Stockholm, Göteborg, Gävle
    "SE4": [(55.60, 13.00), (56.66, 16.36), (56.05, 14.15)],   # Malmö, Kalmar, Kristianstad
}
FORECAST_INTERVAL = int(os.environ.get("FORECAST_INTERVAL", str(3 * 3600)))
ARCHIVE_INTERVAL = int(os.environ.get("ARCHIVE_INTERVAL", str(6 * 3600)))
BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "365"))

HOURLY_VARS = ["wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "sunshine_duration",
               "temperature_2m", "wind_speed_100m", "wind_direction_100m"]
DAILY_VARS = ["sunrise", "sunset", "daylight_duration", "sunshine_duration"]
UA = {"User-Agent": USER_AGENT}

log = logging.getLogger("weather")
stop = threading.Event()


def points(area: str):
    raw = os.environ.get(f"WEATHER_POINTS_{area}")
    if raw:
        return [tuple(float(x) for x in p.split(",")) for p in raw.split(";") if p.strip()]
    return DEFAULT_POINTS.get(area, [])


def uv(speed, direction_deg):
    """Meteorological direction (where the wind comes FROM) -> u, v."""
    r = math.radians(direction_deg)
    return -speed * math.sin(r), -speed * math.cos(r)


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def parse_point(data: dict):
    """One location's response -> ({ts: values}, {day: values})."""
    h = data.get("hourly") or {}
    cols = [h.get(v) or [] for v in HOURLY_VARS]
    hourly = {}
    for t, *vals in zip(h.get("time") or [], *cols):
        rec = dict(zip(HOURLY_VARS, vals))
        if all(v is None for v in vals):
            continue                                             # not published yet
        hourly[int(t)] = rec

    d = data.get("daily") or {}
    dcols = [d.get(v) or [] for v in DAILY_VARS]
    daily = {}
    for t, *vals in zip(d.get("time") or [], *dcols):
        rec = dict(zip(DAILY_VARS, vals))
        if rec["daylight_duration"] is None and rec["sunshine_duration"] is None:
            continue
        daily[datetime.fromtimestamp(int(t), TZ).date().isoformat()] = rec
    return hourly, daily


def merge(parsed):
    """Average several points' parsed data into area rows."""
    hourly_rows, daily_rows = [], []
    for ts in sorted(set().union(*(p[0].keys() for p in parsed))):
        recs = [p[0][ts] for p in parsed if ts in p[0]]
        u10 = [uv(r["wind_speed_10m"], r["wind_direction_10m"] or 0) for r in recs if r["wind_speed_10m"] is not None]
        u100 = [uv(r["wind_speed_100m"], r["wind_direction_100m"] or 0) for r in recs if r["wind_speed_100m"] is not None]
        hourly_rows.append((
            ts,
            _mean([a for a, _ in u10]), _mean([b for _, b in u10]),
            _mean([r["wind_gusts_10m"] for r in recs]),
            _mean([r["sunshine_duration"] for r in recs]),
            _mean([r["temperature_2m"] for r in recs]),
            _mean([a for a, _ in u100]), _mean([b for _, b in u100]),
            _mean([r["wind_speed_100m"] for r in recs]),               # mean speed, not speed of mean vector
        ))
    for day in sorted(set().union(*(p[1].keys() for p in parsed))):
        recs = [p[1][day] for p in parsed if day in p[1]]
        rise, sset = _mean([r["sunrise"] for r in recs]), _mean([r["sunset"] for r in recs])
        daily_rows.append((day, None if rise is None else int(rise), None if sset is None else int(sset),
                           _mean([r["daylight_duration"] for r in recs]), _mean([r["sunshine_duration"] for r in recs])))
    return hourly_rows, daily_rows


def store(conn, area, source, hourly, daily):
    now = int(time.time())
    with conn:
        conn.executemany(
            """INSERT INTO weather (area, ts, source, u, v, gust, sunshine, t2m, u100, v100, ws100, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(area, ts, source) DO UPDATE SET u=excluded.u, v=excluded.v, gust=excluded.gust,
                 sunshine=excluded.sunshine, t2m=excluded.t2m, u100=excluded.u100, v100=excluded.v100,
                 ws100=excluded.ws100, fetched_at=excluded.fetched_at""",
            [(area, ts, source, *vals, now) for ts, *vals in hourly],
        )
        conn.executemany(
            """INSERT INTO sun_daily (area, day, source, sunrise, sunset, daylight, sunshine, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(area, day, source) DO UPDATE SET sunrise=excluded.sunrise, sunset=excluded.sunset,
                 daylight=excluded.daylight, sunshine=excluded.sunshine, fetched_at=excluded.fetched_at""",
            [(area, day, source, *vals, now) for day, *vals in daily],
        )


def request(url, area, extra):
    pts = points(area)
    params = {
        "latitude": ",".join(f"{p[0]:.4f}" for p in pts),
        "longitude": ",".join(f"{p[1]:.4f}" for p in pts),
        "hourly": ",".join(HOURLY_VARS), "daily": ",".join(DAILY_VARS),
        "wind_speed_unit": "ms", "timezone": TZ_NAME, "timeformat": "unixtime", **extra,
    }
    r = requests.get(url, params=params, timeout=120, headers=UA)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict):            # a single location comes back as an object, several as a list
        data = [data]
    return merge([parse_point(d) for d in data])


def fetch_forecast(conn):
    for area in AREAS:
        if not points(area):
            continue
        try:
            hourly, daily = request(FORECAST_URL, area, {"past_days": 7, "forecast_days": 9})
            store(conn, area, "forecast", hourly, daily)
            log.info("forecast %s: %d hours, %d days (%d points)", area, len(hourly), len(daily), len(points(area)))
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            log.warning("forecast %s: %s", area, exc)


def fetch_archive(conn):
    today = datetime.now(TZ).date()
    wanted_start = today - timedelta(days=BACKFILL_DAYS)
    for area in AREAS:
        if not points(area):
            continue
        # Only rows that have the newer columns count, so an upgrade re-fetches the whole history once.
        last, first = conn.execute(
            "SELECT MAX(ts), MIN(ts) FROM weather WHERE area=? AND source='archive' AND ws100 IS NOT NULL", (area,)
        ).fetchone()
        if last is None or datetime.fromtimestamp(first, TZ).date() > wanted_start + timedelta(days=1):
            start = wanted_start
        else:
            start = datetime.fromtimestamp(last, TZ).date() - timedelta(days=2)
        try:
            hourly, daily = request(ARCHIVE_URL, area, {"start_date": start.isoformat(), "end_date": today.isoformat()})
            store(conn, area, "archive", hourly, daily)
            log.info("archive %s %s..%s: %d hours, %d days", area, start, today, len(hourly), len(daily))
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            log.warning("archive %s: %s", area, exc)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = connect()

    if args.once:
        fetch_forecast(conn)
        fetch_archive(conn)
        return

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("areas=%s forecast every %ds, archive every %ds, backfill %dd",
             ",".join(AREAS), FORECAST_INTERVAL, ARCHIVE_INTERVAL, BACKFILL_DAYS)
    next_fc = next_ar = 0.0
    while not stop.is_set():
        now = time.monotonic()
        try:
            if now >= next_fc:
                fetch_forecast(conn)
                next_fc = now + FORECAST_INTERVAL
            if now >= next_ar:
                fetch_archive(conn)
                next_ar = now + ARCHIVE_INTERVAL
        except Exception:
            log.exception("pass failed")
        stop.wait(max(1.0, min(next_fc, next_ar) - time.monotonic()))
    log.info("stopped")


if __name__ == "__main__":
    main()
