#!/usr/bin/env python3
"""
Price forecast for the days after the last published day (usually tomorrow), per Swedish zone.

One gradient-boosting model per zone and quantile (10 %, 50 %, 90 %), trained on stored history:
  * calendar: hour, weekday, weekend/holiday, season
  * weather for the zone and for Sweden as a whole: wind at 100 m, temperature, sunshine
    (observed for training, Open-Meteo forecast for the future)
  * Swedish nuclear capacity offline (planned outages are reported months ahead)
  * Swedish + Norwegian hydro reservoirs
  * the price level of the last 7 days before the last known day, and lead time (1-6 days)

Each run also backtests on the last BACKTEST_DAYS days (trained only on data before them) and stores
the mean absolute error next to a naive forecast ("same hour, average of the last 7 days"),
so the page can show whether the model is worth anything.

Usage
-----
    python forecast.py          # run forever: retrain daily after tomorrow's prices arrive, re-predict every 3 h
    python forecast.py --once   # train + predict once and exit
"""
import argparse
import logging
import math
import os
import signal
import threading
import time
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

import market
from db import connect

TZ = ZoneInfo("Europe/Stockholm")
ZONES = [z for z in os.environ.get("AREAS", "SE1,SE2,SE3,SE4").split(",") if z.strip().startswith("SE")]
LEADS = range(1, 7)
MIN_DAYS = int(os.environ.get("FORECAST_MIN_DAYS", "90"))
BACKTEST_DAYS = int(os.environ.get("FORECAST_BACKTEST_DAYS", "60"))
QUANTILES = (0.1, 0.5, 0.9)
PRIORITY = {"archive": 2, "forecast": 1}
FEATURES = ["hour", "dow", "weekend", "holiday", "doy_sin", "doy_cos", "lead",
            "ws100", "t2m", "sun", "ws100_se", "t2m_se", "nuclear_off", "reservoir",
            "last7", "last7_hour", "last1"]

log = logging.getLogger("forecast")
stop = threading.Event()


def holidays(year):
    """Fixed-date Swedish public holidays plus Easter-related ones and Midsummer Eve."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month, day = divmod(h + l_ - 7 * m + 114, 31)
    easter = date(year, month, day + 1)
    midsummer_eve = next(date(year, 6, d_) for d_ in range(19, 26) if date(year, 6, d_).weekday() == 4)
    return {date(year, 1, 1), date(year, 1, 6), date(year, 5, 1), date(year, 6, 6), date(year, 12, 24),
            date(year, 12, 25), date(year, 12, 26), date(year, 12, 31), easter - timedelta(days=2),
            easter + timedelta(days=1), easter + timedelta(days=39), midsummer_eve}


class Data:
    """Everything the features need, loaded once per run."""

    def __init__(self, conn, start_ts, end_ts):
        self.prices = {}
        for z in ZONES:
            rows = conn.execute("SELECT start_ts, end_ts - start_ts, price FROM prices WHERE area=? AND start_ts >= ? AND start_ts < ?",
                                (z, start_ts, end_ts)).fetchall()
            self.prices[z] = market.hourly(rows)                      # {hour_ts: SEK/MWh}
        best = {}
        for z, ts, src, ws, t, sun in conn.execute(
            "SELECT area, ts, source, ws100, t2m, sunshine FROM weather WHERE ts >= ? AND ts < ?", (start_ts, end_ts)
        ):
            cur = best.get((z, ts))
            if cur is None or PRIORITY.get(src, 0) > PRIORITY.get(cur[0], 0):
                best[(z, ts)] = (src, ws, t, sun)
        self.weather = {k: v[1:] for k, v in best.items()}
        se = defaultdict(list)
        for (z, ts), (ws, t, _s) in self.weather.items():
            if z in ZONES and ws is not None:
                se[ts].append((ws, t))
        self.weather_se = {ts: (sum(a for a, _ in v) / len(v), _mean([b for _, b in v])) for ts, v in se.items()}
        cover = market.outage_coverage_start(conn)
        self.nuclear = market.nuclear_offline(conn, max(start_ts, cover), end_ts) if cover is not None else {}
        res = defaultdict(float)
        for _z, ts, v in conn.execute("SELECT zone, ts, value FROM entsoe_series WHERE kind='res' ORDER BY ts"):
            res[ts] += v / 1e6
        self.res_ts = sorted(res)
        self.res_val = [res[t] for t in self.res_ts]
        self.daily = {}                                               # (zone, day) -> mean price
        self.hourly_by_day = defaultdict(dict)                        # (zone, day) -> {hour: price}
        for z, hp in self.prices.items():
            acc = defaultdict(list)
            for h, p in hp.items():
                loc = datetime.fromtimestamp(h, TZ)
                acc[loc.date()].append(p)
                self.hourly_by_day[(z, loc.date())][loc.hour] = p
            for d, ps in acc.items():
                if len(ps) >= 20:
                    self.daily[(z, d)] = sum(ps) / len(ps)
        self._hol = {}
        self._lv = {}

    def reservoir(self, ts):
        import bisect
        i = bisect.bisect_right(self.res_ts, ts) - 1
        return self.res_val[i] if i >= 0 else np.nan

    def holiday(self, d):
        if d.year not in self._hol:
            self._hol[d.year] = holidays(d.year)
        return d in self._hol[d.year]

    def level(self, z, anchor: date, hour: int):
        key = (z, anchor, hour)
        if key not in self._lv:
            self._lv[key] = self._level(z, anchor, hour)
        return self._lv[key]

    def _level(self, z, anchor: date, hour: int):
        days = [anchor - timedelta(days=i) for i in range(7)]
        vals = [self.daily[(z, d)] for d in days if (z, d) in self.daily]
        if len(vals) < 5:
            return None
        same = [self.hourly_by_day[(z, d)][hour] for d in days if hour in self.hourly_by_day.get((z, d), {})]
        return (sum(vals) / len(vals), sum(same) / len(same) if same else np.nan, self.daily.get((z, anchor), np.nan))

    def row(self, z, h, lead):
        loc = datetime.fromtimestamp(h, TZ)
        anchor = loc.date() - timedelta(days=lead)
        lv = self.level(z, anchor, loc.hour)
        if lv is None:
            return None
        ws, t, sun = self.weather.get((z, h), (None, None, None))
        ws_se, t_se = self.weather_se.get(h, (None, None))
        doy = loc.timetuple().tm_yday
        return [loc.hour, loc.weekday(), int(loc.weekday() >= 5), int(self.holiday(loc.date())),
                math.sin(2 * math.pi * doy / 365.25), math.cos(2 * math.pi * doy / 365.25), lead,
                _nan(ws), _nan(t), _nan(sun), _nan(ws_se), _nan(t_se), _nan(self.nuclear.get(h)),
                self.reservoir(h), lv[0], lv[1], lv[2]]


def _nan(v):
    return np.nan if v is None else v


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def training_set(data, z, until_ts=None):
    X, y, ts = [], [], []
    for h, p in data.prices[z].items():
        if until_ts is not None and h >= until_ts:
            continue
        for lead in LEADS:
            r = data.row(z, h, lead)
            if r is not None:
                X.append(r)
                y.append(p)
                ts.append(h)
    return np.array(X, dtype=float), np.array(y, dtype=float), np.array(ts)


class Model:
    """Quantile models plus the feature columns they use (columns with no values at all are left out,
    e.g. reservoirs and outages when there's no ENTSO-E token)."""

    def __init__(self, cols, models):
        self.cols, self.models = cols, models

    def predict(self, q, X):
        return self.models[q].predict(X[:, self.cols])


def fit(X, y):
    from sklearn.ensemble import HistGradientBoostingRegressor
    finite = ~np.isnan(X)
    cols = [i for i in range(X.shape[1]) if finite[:, i].any() and np.unique(X[finite[:, i], i]).size > 1]
    X = X[:, cols]
    models = {}
    for q in QUANTILES:
        m = HistGradientBoostingRegressor(loss="quantile", quantile=q, max_iter=300, learning_rate=0.06,
                                          max_leaf_nodes=31, min_samples_leaf=40, l2_regularization=1.0, random_state=0)
        m.fit(X, y)
        models[q] = m
    return Model(cols, models)


def last_known_day(data, z):
    days = [d for (zz, d) in data.daily if zz == z]
    return max(days) if days else None


def backtest(data, z):
    """Train on everything before the last BACKTEST_DAYS days, score those days. Returns metrics in öre/kWh."""
    known = last_known_day(data, z)
    if not known:
        return None
    cut = int(datetime.combine(known - timedelta(days=BACKTEST_DAYS), dtime.min, tzinfo=TZ).timestamp())
    X, y, ts = training_set(data, z)
    train, test = ts < cut - 7 * 86400, ts >= cut                    # a week's gap so levels don't leak
    if train.sum() < MIN_DAYS * 24 or test.sum() < 24 * 7:
        return None
    m = fit(X[train], y[train])
    p50 = m.predict(0.5, X[test])
    naive = X[test][:, FEATURES.index("last7_hour")]
    ok = ~np.isnan(naive)
    inside = np.mean((y[test] >= m.predict(0.1, X[test])) & (y[test] <= m.predict(0.9, X[test])))
    return {"mae": round(float(np.mean(np.abs(p50 - y[test]))) / 10, 1),
            "mae_naive": round(float(np.mean(np.abs(naive[ok] - y[test][ok]))) / 10, 1),
            "band_hit": round(float(inside), 2), "hours": int(test.sum()), "days": BACKTEST_DAYS}


def run(conn, do_backtest=True):
    now = datetime.now(TZ)
    end = now + timedelta(days=9)
    data = Data(conn, 0, int(end.timestamp()))
    issued = int(time.time())
    for z in ZONES:
        known = last_known_day(data, z)
        X, y, _ts = training_set(data, z)
        days_of_history = len({d for (zz, d) in data.daily if zz == z})
        if known is None or days_of_history < MIN_DAYS:
            log.info("%s: only %d days of prices, need %d - skipping", z, days_of_history, MIN_DAYS)
            _store_eval(conn, z, None, f"need {MIN_DAYS} days of prices, have {days_of_history}")
            continue
        models = fit(X, y)
        rows, hours = [], []
        for lead in LEADS:
            d = known + timedelta(days=lead)
            t = datetime.combine(d, dtime.min, tzinfo=TZ)
            stop_t = datetime.combine(d + timedelta(days=1), dtime.min, tzinfo=TZ)
            while t < stop_t:
                h = int(t.timestamp())
                r = data.row(z, h, lead)
                if r is not None:
                    rows.append(r)
                    hours.append(h)
                t = datetime.fromtimestamp(h + 3600, TZ)
        if not rows:
            continue
        Xp = np.array(rows, dtype=float)
        preds = {q: models.predict(q, Xp) for q in QUANTILES}
        lo, mid, hi = np.minimum(preds[0.1], preds[0.5]), preds[0.5], np.maximum(preds[0.9], preds[0.5])
        with conn:
            conn.execute("DELETE FROM price_forecast WHERE area=?", (z,))
            conn.executemany("INSERT INTO price_forecast (area, ts, p10, p50, p90, issued_at) VALUES (?,?,?,?,?,?)",
                             [(z, h, float(a), float(b), float(c), issued) for h, a, b, c in zip(hours, lo, mid, hi)])
            save_snapshot(conn, z, now, hours, lo, mid, hi)
        metrics = backtest(data, z) if do_backtest else None
        _store_eval(conn, z, metrics, None, keep_old=not do_backtest)
        log.info("%s: forecast %d hours from %s, backtest %s", z, len(hours), known + timedelta(days=1), metrics)


SNAPSHOT_HOUR = int(os.environ.get("FORECAST_SNAPSHOT_HOUR", "14"))
PRE_PUBLISH_HOUR = 12          # a run at ~12:00 so the "day before" forecast is as fresh as it can be before ~13:00


def save_snapshot(conn, z, now, hours, lo, mid, hi):
    """Save forecasts for later scoring.

    * Tomorrow, while its prices aren't out yet: every run replaces it, so what's kept is the last forecast made
      before publication (scored as "1 day ahead").
    * The days after: the first run after SNAPSHOT_HOUR each day (tomorrow's prices are out by then), "2+ days ahead".
    """
    day = now.date().isoformat()
    rows = [(z, day, h, (datetime.fromtimestamp(h, TZ).date() - now.date()).days, float(a), float(b), float(c))
            for h, a, b, c in zip(hours, lo, mid, hi)]
    sql = "INTO forecast_history (area, issued_day, ts, days_ahead, p10, p50, p90) VALUES (?,?,?,?,?,?,?)"
    saved = False
    first = [r for r in rows if r[3] == 1]
    if first:                                       # only there while tomorrow is unpublished
        conn.executemany("INSERT OR REPLACE " + sql, first)
        saved = True
    later = [r for r in rows if r[3] >= 2]
    if now.hour >= SNAPSHOT_HOUR and later and not conn.execute(
            "SELECT 1 FROM forecast_history WHERE area=? AND issued_day=? AND days_ahead >= 2 LIMIT 1", (z, day)).fetchone():
        conn.executemany("INSERT OR IGNORE " + sql, later)
        log.info("%s: saved forecast snapshot for %s (%d hours)", z, day, len(later))
        saved = True
    return saved


def _next_wait(now):
    """Every 3 h, but never sleep past PRE_PUBLISH_HOUR:00 so a run lands just before tomorrow's prices come out."""
    target = now.replace(hour=PRE_PUBLISH_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(60, min(3 * 3600, (target - now).total_seconds()))


def accuracy(conn, z, since_ts, until_ts):
    """Score saved forecasts against the real prices. Returns per days_ahead: n, mae, bias, band hit (öre/kWh)."""
    rows = conn.execute("SELECT start_ts, end_ts - start_ts, price FROM prices WHERE area=? AND start_ts >= ? AND start_ts < ?",
                        (z, since_ts, until_ts)).fetchall()
    actual = market.hourly(rows)
    by = defaultdict(lambda: [0, 0.0, 0.0, 0])
    pairs = []
    for ts, ahead, lo, mid, hi, issued in conn.execute(
        """SELECT ts, days_ahead, p10, p50, p90, issued_day FROM forecast_history
           WHERE area=? AND ts >= ? AND ts < ? ORDER BY ts""", (z, since_ts, until_ts)):
        a = actual.get(ts)
        if a is None:
            continue
        b = by[ahead]
        b[0] += 1
        b[1] += abs(mid - a)
        b[2] += mid - a
        b[3] += int(lo <= a <= hi)
        pairs.append((ts, ahead, lo, mid, hi, a, issued))
    stats = [{"days_ahead": k, "hours": n, "mae": round(e / n / 10, 1), "bias": round(bias / n / 10, 1),
              "band_hit": round(hit / n, 2)} for k, (n, e, bias, hit) in sorted(by.items()) if n]
    return stats, pairs, actual


def _store_eval(conn, z, metrics, message, keep_old=False):
    import json
    with conn:
        if keep_old and metrics is None and message is None:
            conn.execute("UPDATE forecast_eval SET updated=? WHERE area=?", (int(time.time()), z))
            return
        conn.execute("INSERT OR REPLACE INTO forecast_eval (area, metrics, message, updated) VALUES (?,?,?,?)",
                     (z, json.dumps(metrics) if metrics else None, message, int(time.time())))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    conn = connect()
    if args.once:
        run(conn)
        return
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    last_full = None
    while not stop.is_set():
        now = datetime.now(TZ)
        try:
            # full retrain + backtest once a day after tomorrow's prices (14:00), otherwise just refresh with new weather
            full = last_full != now.date() and now.hour >= 14 or last_full is None
            run(conn, do_backtest=full)
            if full:
                last_full = now.date()
        except Exception:
            log.exception("forecast run failed")
        stop.wait(_next_wait(datetime.now(TZ)))
    log.info("stopped")


if __name__ == "__main__":
    main()
