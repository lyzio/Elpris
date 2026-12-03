#!/usr/bin/env python3
"""
Nord Pool day-ahead retriever -> SQLite.

Fetches 15-minute (quarterly) day-ahead prices for the configured bidding
areas from the public Nord Pool data portal and stores them in SQLite.

Rate limit
----------
One delivery day (all areas in a single request) per tick, where
tick = 3600 / 7 s (~8.6 min). That caps retrieval at one week of data per hour.

Priority on every tick
----------------------
1. Tomorrow, once Nord Pool has published (after ~13:00 CET)
2. Today, if not stored as final
3. Backfill: the newest day not yet stored, going back BACKFILL_DAYS

Usage
-----
    python retriever.py                 # run forever
    python retriever.py --once          # run a single tick and exit
    python retriever.py --date 2026-10-30   # fetch one specific day and exit
"""
import argparse
import logging
import os
import signal
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from db import connect
from version import USER_AGENT

API_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
AREAS = [a.strip().upper() for a in os.environ.get("AREAS", "SE1,SE2,SE3,SE4").split(",") if a.strip()]
CURRENCY = os.environ.get("CURRENCY", "SEK").upper()
BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "365"))
RETRY_SECONDS = int(os.environ.get("RETRY_SECONDS", "1800"))   # min gap before re-trying a non-final day
PUBLISH_HOUR = int(os.environ.get("PUBLISH_HOUR", "13"))       # local hour when tomorrow's prices are expected
TICK_SECONDS = 3600 / 7                                        # one day per 1/7 hour => one week per hour
TZ = ZoneInfo("Europe/Stockholm")                              # same as CET/CEST, defines the delivery day

log = logging.getLogger("retriever")
stop = threading.Event()


def to_epoch(value: str) -> int:
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def fetch_day(day: date):
    """Return (rows, status). rows is None when Nord Pool has no data (HTTP 204)."""
    params = {
        "date": day.isoformat(),
        "market": "DayAhead",
        "deliveryArea": ",".join(AREAS),
        "currency": CURRENCY,
    }
    resp = requests.get(
        API_URL,
        params=params,
        timeout=30,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    if resp.status_code == 204:
        return None, "nodata"
    resp.raise_for_status()
    return parse(resp.json())


def parse(data: dict):
    rows = []
    for entry in data.get("multiAreaEntries") or []:
        start, end = to_epoch(entry["deliveryStart"]), to_epoch(entry["deliveryEnd"])
        for area, price in (entry.get("entryPerArea") or {}).items():
            if area in AREAS and price is not None:
                rows.append((area, start, end, float(price)))
    if not rows:
        return None, "nodata"
    states = data.get("areaStates") or []
    final = bool(states) and all(str(s.get("state", "")).lower() == "final" for s in states)
    return rows, "final" if final else "preliminary"


def write_log(conn, day: date, status: str, entries: int = 0, message: str | None = None):
    conn.execute(
        """INSERT INTO fetch_log (delivery_date, status, entries, fetched_at, message)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(delivery_date) DO UPDATE SET
             status=excluded.status, entries=excluded.entries,
             fetched_at=excluded.fetched_at, message=excluded.message""",
        (day.isoformat(), status, entries, int(time.time()), message),
    )


def store(conn, day: date, rows, status: str):
    with conn:
        # Nord Pool is the source of truth for the days it serves: drop anything else stored for them
        # (e.g. hourly ENTSO-E backfill) so slots of different lengths never overlap.
        for area in {r[0] for r in rows}:
            starts = [r[1] for r in rows if r[0] == area]
            conn.execute("DELETE FROM prices WHERE area=? AND start_ts >= ? AND start_ts <= ?",
                         (area, min(starts), max(starts)))
        conn.executemany(
            """INSERT INTO prices (area, start_ts, end_ts, price) VALUES (?, ?, ?, ?)
               ON CONFLICT(area, start_ts) DO UPDATE SET end_ts=excluded.end_ts, price=excluded.price""",
            rows,
        )
        write_log(conn, day, status, len(rows))


def run_day(conn, day: date):
    try:
        rows, status = fetch_day(day)
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else 0
        # 4xx = Nord Pool won't serve this day (e.g. too old); don't keep asking.
        status = "nodata" if 400 <= code < 500 and code != 429 else "error"
        with conn:
            write_log(conn, day, status, 0, f"HTTP {code}")
        log.warning("%s: HTTP %s -> %s", day, code, status)
        return
    except (requests.RequestException, ValueError, KeyError) as exc:
        with conn:
            write_log(conn, day, "error", 0, str(exc)[:500])
        log.warning("%s: %s", day, exc)
        return

    if rows is None:
        with conn:
            write_log(conn, day, "nodata")
        log.info("%s: no data published", day)
        return

    store(conn, day, rows, status)
    log.info("%s: stored %d prices (%s)", day, len(rows), status)


def pick_day(conn, now: datetime) -> date | None:
    """Choose the single day to fetch this tick."""
    known = {
        d: (status, fetched_at)
        for d, status, fetched_at in conn.execute("SELECT delivery_date, status, fetched_at FROM fetch_log")
    }
    now_ts = int(time.time())

    def status_of(d: date):
        return known.get(d.isoformat(), (None, 0))[0]

    def tried_recently(d: date):
        k = d.isoformat()
        return k in known and now_ts - known[k][1] < RETRY_SECONDS

    today = now.date()
    tomorrow = today + timedelta(days=1)

    if now.hour >= PUBLISH_HOUR and status_of(tomorrow) != "final" and not tried_recently(tomorrow):
        return tomorrow
    if status_of(today) != "final" and not tried_recently(today):
        return today
    for i in range(1, BACKFILL_DAYS + 1):
        d = today - timedelta(days=i)
        st = status_of(d)
        if st in ("final", "nodata"):
            continue
        if st is not None and tried_recently(d):     # preliminary/error: wait before retrying
            continue
        return d
    return None


def tick(conn):
    day = pick_day(conn, datetime.now(TZ))
    if day:
        run_day(conn, day)
    else:
        log.debug("nothing to fetch")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="run a single tick and exit")
    parser.add_argument("--date", type=date.fromisoformat, help="fetch this delivery date and exit")
    args = parser.parse_args()

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    conn = connect()

    if args.date:
        run_day(conn, args.date)
        return
    if args.once:
        tick(conn)
        return

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    log.info("areas=%s currency=%s backfill=%dd tick=%.0fs", ",".join(AREAS), CURRENCY, BACKFILL_DAYS, TICK_SECONDS)
    while not stop.is_set():
        started = time.monotonic()
        try:
            tick(conn)
        except Exception:                            # never let one bad tick kill the loop
            log.exception("tick failed")
        stop.wait(max(0.0, TICK_SECONDS - (time.monotonic() - started)))
    log.info("stopped")


if __name__ == "__main__":
    main()
