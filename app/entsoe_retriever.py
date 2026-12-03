#!/usr/bin/env python3
"""
ENTSO-E retriever -> SQLite.

Datasets (each tracked separately in entsoe_progress):
  price:<zone>    day-ahead prices (A44) for SE1-4 and neighbours, EUR/MWh
  flow:<a>><b>    physical cross-border flows (A11), MW
  gen:<zone>      actual generation per production type (A75), MW
  load:<zone>     actual total load (A65), MW
  res:<country>   weekly hydro reservoir filling (A72), MWh
  outage:<zone>   unavailability of generation units (A80), incl. planned months ahead

Each tick does one request: first any dataset whose recent window is due
(prices every 30 min, the rest hourly, reservoirs daily, outages every 6 h),
otherwise the next backfill chunk, newest gaps first, back BACKFILL_DAYS.

Swedish day-ahead prices from ENTSO-E are converted to SEK with the ECB daily
rate and written into the main price table only where Nord Pool data is missing,
which fills in history Nord Pool's free API no longer serves.

Usage
-----
    python entsoe_retriever.py            # run forever
    python entsoe_retriever.py --probe    # one small request per dataset type, print what came back
"""
import argparse
import bisect
import logging
import os
import signal
import threading
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import requests

import entsoe
from db import connect

TZ = ZoneInfo("Europe/Stockholm")
TOKEN = os.environ.get("ENTSOE_TOKEN", "").strip()
BACKFILL_DAYS = int(os.environ.get("ENTSOE_BACKFILL_DAYS", os.environ.get("BACKFILL_DAYS", "1095")))
TICK = float(os.environ.get("ENTSOE_TICK", "3"))                 # seconds between requests (limit is 400/min)
SE_ZONES = ["SE1", "SE2", "SE3", "SE4"]
PRICE_ZONES = [z.strip() for z in os.environ.get("ENTSOE_PRICE_ZONES", "SE1,SE2,SE3,SE4,DE_LU,PL,LT,DK2,DK1,FI,NO1,NO2,NO3,NO4,NO5,EE,LV").split(",") if z.strip()]
FLOW_PAIRS = [tuple(p.split("-")) for p in os.environ.get(
    "ENTSOE_FLOW_PAIRS",
    "SE4-DE_LU,SE4-PL,SE4-LT,SE4-DK2,SE3-SE4,SE2-SE3,SE1-SE2,SE3-DK1,SE3-FI,SE1-FI,SE3-NO1,SE2-NO3,SE2-NO4,SE1-NO4").split(",") if p.strip()]
GEN_ZONES = [z.strip() for z in os.environ.get(
    "ENTSOE_GEN_ZONES", "SE1,SE2,SE3,SE4,NO1,NO2,NO3,NO4,NO5,FI,DK1,DK2,DE_LU,PL,LT").split(",") if z.strip()]
OUTAGE_ZONES = [z.strip() for z in os.environ.get("ENTSOE_OUTAGE_ZONES", "SE3").split(",") if z.strip()]

log = logging.getLogger("entsoe")
stop = threading.Event()


def build_datasets():
    ds = {}
    for z in PRICE_ZONES:
        eic = entsoe.ZONES[z]
        ds[f"price:{z}"] = dict(kind="price", zone=z, chunk=60, every=1800, ahead=2,
                                params={"documentType": "A44", "in_Domain": eic, "out_Domain": eic})
    for a, b in FLOW_PAIRS:
        for src, dst in ((a, b), (b, a)):
            ds[f"flow:{src}>{dst}"] = dict(kind="flow", zone=f"{src}>{dst}", chunk=90, every=3600, ahead=0,
                                           params={"documentType": "A11", "out_Domain": entsoe.ZONES[src],
                                                   "in_Domain": entsoe.ZONES[dst]})
    for z in GEN_ZONES:                                   # neighbours too: needed for import-adjusted CO2
        ds[f"gen:{z}"] = dict(kind="gen", zone=z, chunk=30, every=3600, ahead=0,
                              params={"documentType": "A75", "processType": "A16", "in_Domain": entsoe.ZONES[z]})
    for z in SE_ZONES:
        eic = entsoe.ZONES[z]
        ds[f"load:{z}"] = dict(kind="load", zone=z, chunk=90, every=3600, ahead=0,
                               params={"documentType": "A65", "processType": "A16", "outBiddingZone_Domain": eic})
    for c, eic in entsoe.COUNTRIES.items():
        ds[f"res:{c}"] = dict(kind="res", zone=c, chunk=360, every=86400, ahead=0,
                              params={"documentType": "A72", "processType": "A16", "in_Domain": eic})
    for z in OUTAGE_ZONES:
        ds[f"outage:{z}"] = dict(kind="outage", zone=z, chunk=30, every=6 * 3600, ahead=120,
                                 params={"documentType": "A80", "biddingZone_Domain": entsoe.ZONES[z]})
    return ds


DATASETS = build_datasets()


def local_midnight(d: date) -> datetime:
    return datetime.combine(d, dtime.min, tzinfo=TZ)


# ---------------- storing ----------------

def store_series(conn, spec, parsed):
    rows = []
    for meta, points in parsed:
        if spec["kind"] == "gen" and meta["out"] and not meta["in"]:
            continue                                         # consumption by pumped storage, not generation
        sub = (meta["psr"] or "") if spec["kind"] == "gen" else ""
        for ts, dur, val in points:
            rows.append((spec["kind"], spec["zone"], sub, ts, dur, val))
    if spec["kind"] == "price":
        rows = [(k, z, s, ts, d, v) for (k, z, s), pts in _group(rows) for ts, d, v in entsoe.finest(pts)]
    with conn:
        conn.executemany("INSERT OR REPLACE INTO entsoe_series (kind, zone, sub, ts, dur, value) VALUES (?,?,?,?,?,?)", rows)
    return len(rows)


def _group(rows):
    g = {}
    for k, z, s, ts, d, v in rows:
        g.setdefault((k, z, s), []).append((ts, d, v))
    return g.items()


def store_outages(conn, spec, docs):
    n = 0
    with conn:
        for doc in docs:
            cur = conn.execute("SELECT MAX(revision) FROM outages WHERE mrid=?", (doc["mrid"],)).fetchone()[0]
            if cur is not None and cur > doc["revision"]:
                continue                                     # we already have a newer revision
            conn.execute("DELETE FROM outages WHERE mrid=?", (doc["mrid"],))
            if doc["status"] in ("A09", "A13"):              # cancelled / withdrawn
                continue
            conn.executemany(
                """INSERT OR REPLACE INTO outages (mrid, revision, zone, unit, psr, business, nominal_mw, start_ts, end_ts, avail_mw)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [(doc["mrid"], doc["revision"], spec["zone"], *row) for row in doc["rows"]],
            )
            n += 1
    return n


def fx_rates(conn):
    return sorted(conn.execute("SELECT day, sek_per_eur FROM fx ORDER BY day").fetchall())


def sync_se_prices(conn, start_ts=0, end_ts=2 ** 40):
    """Copy ENTSO-E Swedish prices into `prices` (SEK) where Nord Pool has nothing for that slot."""
    rates = fx_rates(conn)
    if not rates:
        return 0
    days = [r[0] for r in rates]

    def rate_for(ts):
        d = datetime.fromtimestamp(ts, TZ).date().isoformat()
        i = bisect.bisect_right(days, d) - 1                 # same day or the last business day before
        return rates[max(i, 0)][1]

    rows = conn.execute(
        """SELECT e.zone, e.ts, e.dur, e.value FROM entsoe_series e
           WHERE e.kind='price' AND e.zone IN ('SE1','SE2','SE3','SE4') AND e.ts >= ? AND e.ts < ?
             AND NOT EXISTS (SELECT 1 FROM prices p WHERE p.area=e.zone AND p.start_ts >= e.ts - 3600
                             AND p.start_ts < e.ts + e.dur AND p.end_ts > e.ts)""",
        (start_ts, end_ts),
    ).fetchall()
    with conn:
        conn.executemany("INSERT OR IGNORE INTO prices (area, start_ts, end_ts, price) VALUES (?,?,?,?)",
                         [(z, ts, ts + dur, v * rate_for(ts)) for z, ts, dur, v in rows])
    return len(rows)


# ---------------- jobs ----------------

def fetch(conn, client, key, start: datetime, end: datetime):
    spec = DATASETS[key]
    params = {**spec["params"], "periodStart": entsoe.fmt_period(start), "periodEnd": entsoe.fmt_period(end)}
    if spec["kind"] == "outage":
        n = store_outages(conn, spec, client.unavailability(params))
    else:
        n = store_series(conn, spec, client.series(params))
        if spec["kind"] == "price" and spec["zone"] in SE_ZONES:
            sync_se_prices(conn, int(start.timestamp()), int(end.timestamp()))
    return n


def progress(conn):
    return {k: (o, r or 0) for k, o, r in conn.execute("SELECT dataset, oldest_day, recent_at FROM entsoe_progress")}


def set_progress(conn, key, **kw):
    conn.execute("INSERT OR IGNORE INTO entsoe_progress (dataset) VALUES (?)", (key,))
    for col, val in kw.items():
        conn.execute(f"UPDATE entsoe_progress SET {col}=? WHERE dataset=?", (val, key))
    conn.commit()


def next_job(conn, now: datetime):
    prog = progress(conn)
    now_ts = int(now.timestamp())
    today = now.date()
    # 1) recent windows that are due
    for key, spec in DATASETS.items():
        _oldest, recent_at = prog.get(key, (None, 0))
        if now_ts - recent_at >= spec["every"]:
            back = 30 if spec["kind"] in ("outage", "res") else 3
            return ("recent", key, local_midnight(today - timedelta(days=back)),
                    local_midnight(today + timedelta(days=1 + spec["ahead"])))
    # 2) backfill, the dataset with the newest gap first
    target = today - timedelta(days=BACKFILL_DAYS)
    best = None
    for key, spec in DATASETS.items():
        oldest = prog.get(key, (None, 0))[0]
        oldest = date.fromisoformat(oldest) if oldest else today - timedelta(days=3)
        if oldest <= target:
            continue
        if best is None or oldest > best[1]:
            best = (key, oldest)
    if best:
        key, oldest = best
        start = max(oldest - timedelta(days=DATASETS[key]["chunk"]), target)
        return ("backfill", key, local_midnight(start), local_midnight(oldest))
    return None


def run_job(conn, client, job):
    kind, key, start, end = job
    try:
        n = fetch(conn, client, key, start, end)
        msg = f"{kind} {start.date()}..{end.date()}: {n}"
        if kind == "recent":
            set_progress(conn, key, recent_at=int(time.time()), message=msg)
        else:
            set_progress(conn, key, oldest_day=start.date().isoformat(), message=msg)
        log.info("%s %s", key, msg)
        return True
    except entsoe.EntsoeError as exc:
        log.warning("%s %s %s..%s: %s", key, kind, start.date(), end.date(), exc)
        if exc.retry:
            return False                                     # try again later, don't advance
        if kind == "recent":
            set_progress(conn, key, recent_at=int(time.time()), message=str(exc)[:300])
        else:
            set_progress(conn, key, oldest_day=start.date().isoformat(), message=str(exc)[:300])
        return True
    except (requests.RequestException, ValueError) as exc:
        log.warning("%s %s: %s", key, kind, exc)
        return False


def update_fx(conn):
    have = conn.execute("SELECT MAX(day), MIN(day) FROM fx").fetchone()
    want = (date.today() - timedelta(days=BACKFILL_DAYS + 10)).isoformat()
    start = want if not have[1] or have[1] > want else (date.fromisoformat(have[0]) - timedelta(days=7)).isoformat()
    rates = entsoe.ecb_sek_per_eur(start)
    with conn:
        conn.executemany("INSERT OR REPLACE INTO fx (day, sek_per_eur) VALUES (?,?)", rates.items())
    n = sync_se_prices(conn)
    log.info("fx: %d rates from %s; %d Swedish price slots filled from ENTSO-E", len(rates), start, n)


def probe(conn, client):
    """One small request per dataset type for yesterday, to check the token and parameters."""
    y = datetime.now(TZ).date() - timedelta(days=1)
    start, end = local_midnight(y), local_midnight(y + timedelta(days=1))
    seen = set()
    for key, spec in DATASETS.items():
        if spec["kind"] in seen:
            continue
        seen.add(spec["kind"])
        if spec["kind"] == "res":
            start2 = local_midnight(y - timedelta(days=21))
        else:
            start2 = start
        try:
            n = fetch(conn, client, key, start2, end)
            print(f"OK    {key:22s} {n} rows/documents")
        except Exception as exc:                             # noqa: BLE001 - report everything
            print(f"FAIL  {key:22s} {exc}")
    try:
        update_fx(conn)
        print("OK    fx (ECB EUR/SEK)")
    except Exception as exc:                                 # noqa: BLE001
        print(f"FAIL  fx (ECB EUR/SEK) {exc}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not TOKEN:
        log.error("ENTSOE_TOKEN is not set - put it in .env next to the compose file")
        if not args.probe:
            while not stop.wait(3600):
                pass
        return
    conn = connect()
    client = entsoe.Client(TOKEN)
    if args.probe:
        probe(conn, client)
        return

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    log.info("%d datasets, backfill %d days, %.1fs between requests", len(DATASETS), BACKFILL_DAYS, TICK)
    next_fx = 0.0
    backoff = TICK
    while not stop.is_set():
        try:
            if time.monotonic() >= next_fx:
                try:
                    update_fx(conn)
                    next_fx = time.monotonic() + 6 * 3600
                except (requests.RequestException, ValueError) as exc:
                    log.warning("fx: %s", exc)
                    next_fx = time.monotonic() + 1800
            job = next_job(conn, datetime.now(TZ))
            if job is None:
                stop.wait(60)
                continue
            ok = run_job(conn, client, job)
            backoff = TICK if ok else min(backoff * 2, 600)
        except Exception:
            log.exception("tick failed")
            backoff = min(backoff * 2, 600)
        stop.wait(backoff)
    log.info("stopped")


if __name__ == "__main__":
    main()
