import math
import random
from datetime import date, datetime, time as dtime, timedelta

import forecast
from conftest import TZ


def test_swedish_holidays():
    h = forecast.holidays(2026)
    assert date(2026, 4, 3) in h            # Good Friday (Easter Sunday 5 April 2026)
    assert date(2026, 4, 6) in h            # Easter Monday
    assert date(2026, 6, 19) in h           # Midsummer Eve
    assert date(2026, 12, 24) in h and date(2026, 3, 3) not in h


def test_forecast_learns_wind(conn, monkeypatch):
    import weather_retriever as W
    monkeypatch.setattr(forecast, "ZONES", ["SE3"])
    monkeypatch.setattr(forecast, "MIN_DAYS", 40)
    monkeypatch.setattr(forecast, "BACKTEST_DAYS", 14)
    random.seed(1)
    today = datetime.now(TZ).date()
    prices, weather = [], []
    for i in range(-100, 9):
        d = today + timedelta(days=i)
        ws = 2 + 10 * random.random()                          # one wind level per day
        for h in range(24):
            ts = int(datetime.combine(d, dtime(h), tzinfo=TZ).timestamp())
            u, v = W.uv(ws, 230)
            weather.append((ts, u, v, ws, 0, 5, u, v, ws))
            if i <= 1:                                         # prices known through tomorrow
                prices.append(("SE3", ts, ts + 3600, 1500 - 100 * ws + 200 * math.sin(h / 24 * 2 * math.pi)))
    with conn:
        conn.executemany("INSERT INTO prices VALUES (?,?,?,?)", prices)
    W.store(conn, "SE3", "archive", weather, [])
    forecast.run(conn)
    n, = conn.execute("SELECT COUNT(*) FROM price_forecast WHERE area='SE3'").fetchone()
    assert n == 6 * 24
    import json
    ev = json.loads(conn.execute("SELECT metrics FROM forecast_eval WHERE area='SE3'").fetchone()[0])
    assert ev["mae"] < ev["mae_naive"]                         # wind explains the price, the naive guess can't know it


def test_snapshot_once_per_day_and_scoring(conn):
    now = datetime.now(TZ).replace(hour=15, minute=0, second=0, microsecond=0)
    hours = [int((now + timedelta(days=2)).replace(hour=h).timestamp()) for h in range(3)]
    lo, mid, hi = [900.0] * 3, [1000.0] * 3, [1100.0] * 3
    assert forecast.save_snapshot(conn, "SE3", now, hours, lo, mid, hi)
    assert not forecast.save_snapshot(conn, "SE3", now + timedelta(hours=3), hours, lo, mid, hi)   # one per day
    assert not forecast.save_snapshot(conn, "SE4", now.replace(hour=9), hours, lo, mid, hi)       # too early
    with conn:
        conn.executemany("INSERT INTO prices VALUES ('SE3', ?, ?, ?)",
                         [(h, h + 3600, p) for h, p in zip(hours, (1000.0, 1200.0, 950.0))])
    stats, pairs, _ = forecast.accuracy(conn, "SE3", hours[0], hours[-1] + 3600)
    assert stats == [{"days_ahead": 2, "hours": 3, "mae": round((0 + 200 + 50) / 3 / 10, 1),
                      "bias": round((0 - 200 + 50) / 3 / 10, 1), "band_hit": round(2 / 3, 2)}]


def test_last_forecast_before_publication_is_kept(conn):
    """Tomorrow's forecast is replaced on every run until its prices are out; the last one is scored as 1 day ahead."""
    morning = datetime.now(TZ).replace(hour=9, minute=0, second=0, microsecond=0)
    tmr = [int((morning + timedelta(days=1)).replace(hour=h).timestamp()) for h in range(2)]
    later = [int((morning + timedelta(days=2)).replace(hour=h).timestamp()) for h in range(2)]
    hours = tmr + later
    assert forecast.save_snapshot(conn, "SE3", morning, hours, [1.0] * 4, [500.0] * 4, [900.0] * 4)
    assert forecast.save_snapshot(conn, "SE3", morning.replace(hour=12), hours, [1.0] * 4, [800.0] * 4, [900.0] * 4)
    # 15:00: tomorrow is published, the run starts the day after – the 12:00 forecast for tomorrow stays
    assert forecast.save_snapshot(conn, "SE3", morning.replace(hour=15), later, [1.0] * 2, [700.0] * 2, [900.0] * 2)
    got = dict(((a, ts), p) for ts, a, p in conn.execute("SELECT ts, days_ahead, p50 FROM forecast_history"))
    assert {got[(1, t)] for t in tmr} == {800.0} and {got[(2, t)] for t in later} == {700.0}


def test_runs_land_before_publication():
    noon = datetime.now(TZ).replace(hour=forecast.PRE_PUBLISH_HOUR, minute=0, second=0, microsecond=0)
    assert forecast._next_wait(noon - timedelta(hours=1, minutes=30)) == 90 * 60
    assert forecast._next_wait(noon + timedelta(minutes=5)) == 3 * 3600
