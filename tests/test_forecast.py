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
