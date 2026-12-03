import os
import sys
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import pytest

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, os.path.abspath(APP))
TZ = ZoneInfo("Europe/Stockholm")


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    path = str(tmp_path / "test.db")
    monkeypatch.setenv("DB_PATH", path)
    import db
    monkeypatch.setattr(db, "DB_PATH", path)
    c = db.connect(path)
    yield c
    c.close()


def add_prices(conn, area, day, spot_ore_by_hour, step=900):
    """Insert a day of prices; spot_ore_by_hour(h) -> öre/kWh."""
    t = datetime.combine(day, dtime.min, tzinfo=TZ)
    end = t + timedelta(days=1)
    rows = []
    while t < end:
        ts = int(t.timestamp())
        rows.append((area, ts, ts + step, spot_ore_by_hour(t.hour) * 10))
        t += timedelta(seconds=step)
    with conn:
        conn.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?)", rows)
