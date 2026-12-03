import json
from datetime import datetime, timedelta

import charging as ch
from conftest import TZ, add_prices


def charger(conn, **kw):
    return ch.get_charger(conn, ch.create_charger(conn, kw))


def test_total_price_formula():
    s = {"vat": 25.0, "fees": [{"name": "a", "ore": 40, "vat": True}, {"name": "b", "ore": 10, "vat": False}]}
    assert ch.total_ore(60, s) == (60 + 40) * 1.25 + 10


def test_cheapest_window_handles_quarters_and_gaps():
    base = 1_800_000_000
    prices = [3, 3, 1, 1, 1, 1, 2, 2]                     # 15-min slots, kr
    sl = [(base + i * 900, base + (i + 1) * 900, 0, p) for i, p in enumerate(prices)]
    start, end, avg = ch.cheapest_window(sl, 1, base, base + 8 * 900)
    assert (start - base) // 900 == 2 and avg == 1
    gap = sl[:3] + sl[4:]                                  # a missing slot breaks contiguity
    assert ch.cheapest_window(gap, 1, base, base + 8 * 900)[2] > 1


def test_rule_cleaning_and_summary():
    r = ch.clean_rule({"trigger": "price", "metric": "avg", "condition": "below", "value": "1,5"})
    assert r["metric"] == "current" and r["value"] == 1.5
    assert ch.describe(r) == "When the current price drops below 1,50 kr"
    r = ch.clean_rule({"trigger": "time", "time": "21:30", "weekdays": [0, 2], "metric": "window", "hours": 4, "until": "07:00"})
    assert ch.describe(r) == "Mon, Wed at 21:30: cheapest 4 h before 07:00"


def test_chargers_have_separate_prices(conn):
    today = datetime.now(TZ).date()
    add_prices(conn, "SE3", today, lambda h: 100)
    add_prices(conn, "SE4", today, lambda h: 200)
    a = charger(conn, name="Home", area="SE3", fees=[], vat=0)
    b = charger(conn, name="Cabin", area="SE4", fees=[{"name": "net", "ore": 50, "vat": False}], vat=0)
    rule = ch.clean_rule({"trigger": "time", "time": "06:00", "metric": "avg", "day": "today"})
    ra, rb = ch.evaluate(conn, a, rule), ch.evaluate(conn, b, rule)
    assert round(ra["value"], 2) == 1.0 and round(rb["value"], 2) == 2.5
    assert ra["text"].startswith("🟢 Home idag") and "Cabin" in rb["text"]


def _rule(conn, cid, rule):
    with conn:
        conn.execute("INSERT INTO charge_rules (charger_id, rule, enabled, created_at) VALUES (?, ?, 1, 0)",
                     (cid, json.dumps(ch.clean_rule(rule))))


def test_tick_dedupes_and_edges(conn, monkeypatch):
    sent = []
    monkeypatch.setattr(ch, "send", lambda targets, title, body: (sent.append((title, body)) or (True, "ok")))
    now = datetime.now(TZ).replace(hour=6, minute=1, second=0, microsecond=0)
    add_prices(conn, "SE3", now.date(), lambda h: 10)
    s = charger(conn, name="Home", area="SE3", vat=0, fees=[])
    _rule(conn, s["id"], {"trigger": "time", "time": "06:00", "metric": "avg", "day": "today"})
    _rule(conn, s["id"], {"trigger": "price", "condition": "below", "value": 1})
    assert len(ch.tick(conn, now)) == 2
    assert ch.tick(conn, now + timedelta(minutes=1)) == []          # neither repeats
    assert sent[0][0] == "Elpris Home"


def test_late_time_rule_is_skipped(conn, monkeypatch):
    monkeypatch.setattr(ch, "send", lambda *a: (_ for _ in ()).throw(AssertionError("must not send")))
    now = datetime.now(TZ).replace(hour=9, minute=0, second=0, microsecond=0)
    add_prices(conn, "SE3", now.date(), lambda h: 10)
    s = charger(conn, area="SE3")
    _rule(conn, s["id"], {"trigger": "time", "time": "06:00", "metric": "avg"})
    assert ch.tick(conn, now) == []


def test_delete_last_charger_refused(conn):
    cid = ch.ensure_charger(conn)
    try:
        ch.delete_charger(conn, cid)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


def test_migration_from_single_charger(tmp_path):
    import sqlite3

    import db
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE ladd_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE ladd_rules (id INTEGER PRIMARY KEY, rule TEXT, enabled INTEGER, last_key TEXT, last_state INTEGER, created_at INTEGER);
        CREATE TABLE ladd_log (id INTEGER PRIMARY KEY, ts INTEGER, rule_id INTEGER, kind TEXT, ok INTEGER, message TEXT);
    """)
    old.execute("INSERT INTO ladd_settings VALUES ('area', ?)", (json.dumps("SE4"),))
    old.execute("INSERT INTO ladd_rules VALUES (1, ?, 1, NULL, 0, 0)", (json.dumps(ch.clean_rule({"trigger": "published"})),))
    old.commit()
    old.close()
    c = db.connect(path)
    (cid, settings), = c.execute("SELECT id, settings FROM chargers").fetchall()
    assert json.loads(settings)["area"] == "SE4"
    assert c.execute("SELECT charger_id FROM charge_rules").fetchall() == [(cid,)]
    assert not c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'ladd_%'").fetchall()


def test_session_cost_and_saving(conn):
    from datetime import date, time as dtime
    d = date(2026, 11, 10)
    add_prices(conn, "SE3", d, lambda h: 10 if h < 6 else 100)          # öre/kWh spot
    s = charger(conn, name="Home", area="SE3", vat=0, fees=[])
    start = datetime.combine(d, dtime(1), tzinfo=TZ)
    ch.add_session(conn, s["id"], start, start + timedelta(hours=4), 10, "night")
    (x,), (m,) = ch.sessions(conn, s["id"])
    assert x["cost"] == 1.0 and x["avg"] == 0.1
    assert x["compare"] == "daily" and x["compare_avg"] == 0.775 and x["saving"] == 6.75
    assert m["month"] == "2026-11" and m["kwh"] == 10 and m["saving"] == 6.75


def test_session_with_missing_prices_has_no_cost(conn):
    s = charger(conn, area="SE3")
    start = datetime(2020, 1, 1, 22, tzinfo=TZ)
    ch.add_session(conn, s["id"], start, start + timedelta(hours=8), 20)
    (x,), _ = ch.sessions(conn, s["id"])
    assert x["cost"] is None and x["coverage"] == 0


def test_co2_rule(conn, monkeypatch):
    import mix
    s = charger(conn, area="SE3")
    monkeypatch.setattr(mix, "latest_consumption", lambda c, z, ts: (ts - ts % 3600 - 3600, 21.4))
    r = ch.clean_rule({"trigger": "price", "metric": "co2", "condition": "below", "value": 25})
    res = ch.evaluate(conn, s, r)
    assert res["met"] and res["text"].startswith("🌱 Charger 1: 21 g CO₂/kWh")


def test_forecast_rule_lists_real_and_forecast_days(conn):
    from datetime import time as dtime
    now = datetime.now(TZ).replace(hour=18, minute=0, second=0, microsecond=0)
    today = now.date()
    s = charger(conn, name="Home", area="SE3", vat=0, fees=[])
    add_prices(conn, "SE3", today + timedelta(days=1), lambda h: 200)          # tomorrow published: 2,00 kr
    rows = []
    for i, ore in ((2, 100), (3, 300)):                                         # forecast: 1,00 and 3,00 kr
        for h in range(24):
            ts = int(datetime.combine(today + timedelta(days=i), dtime(h), tzinfo=TZ).timestamp())
            rows.append(("SE3", ts, ore * 10, ore * 10, ore * 10, 0))
    with conn:
        conn.executemany("INSERT INTO price_forecast (area, ts, p10, p50, p90, issued_at) VALUES (?,?,?,?,?,?)", rows)
    r = ch.clean_rule({"trigger": "time", "time": "18:00", "weekdays": [6], "metric": "forecast"})
    assert ch.describe(r) == "Sun at 18:00: price for the coming days (forecast)"
    res = ch.evaluate(conn, s, r, now)
    lines = res["text"].split("\n")
    assert lines[0] == "📅 Home – laddpris kommande dagar"
    assert lines[1].endswith(" 2,00 kr") and "≈" not in lines[1]                # real price
    assert "≈1,00 kr  ← billigast" in lines[2] and "≈3,00 kr" in lines[3]
    assert lines[-1] == "≈ = prognos" and res["value"] == 1.0


def test_all_chargers_rules_pick_best_site(conn, monkeypatch):
    now = datetime.now(TZ).replace(hour=20, minute=0, second=0, microsecond=0)
    for d in (now.date(), now.date() + timedelta(days=1)):
        add_prices(conn, "SE3", d, lambda h: 100)
        add_prices(conn, "SE1", d, lambda h: 20 if 1 <= h < 5 else 60)
    charger(conn, name="Home", area="SE3", vat=0, fees=[])
    charger(conn, name="Cabin", area="SE1", vat=0, fees=[])
    allc = ch.get_charger(conn, ch.ALL_ID)
    r = ch.clean_rule({"trigger": "time", "time": "20:00", "metric": "window", "hours": 4, "until": "07:00"})
    res = ch.evaluate(conn, allc, r, now)
    lines = res["text"].split("\n")
    assert lines[0] == "🔌 Ladda hos Cabin: 01:00–05:00, snitt 0,20 kr/kWh"
    assert lines[1].startswith("1. Cabin 01:00–05:00") and lines[2].startswith("2. Home")
    r = ch.clean_rule({"trigger": "published", "metric": "avg"})
    assert ch.evaluate(conn, allc, r, now)["text"].startswith("🟢 Billigast imorgon: Cabin")
    # the scheduler sends "all chargers" rules to the shared recipients
    sent = []
    monkeypatch.setattr(ch, "send", lambda targets, title, body: (sent.append((targets, title, body)) or (True, "ok")))
    ch.update_all(conn, {"targets": ["json://example"]})
    with conn:
        conn.execute("INSERT INTO charge_rules (charger_id, rule, enabled, created_at) VALUES (0, ?, 1, 0)",
                     (json.dumps(ch.clean_rule({"trigger": "time", "time": "20:00", "metric": "window", "hours": 4, "until": "07:00"})),))
    assert len(ch.tick(conn, now)) == 1 and sent[0][0] == ["json://example"] and sent[0][1] == "Elpris Alla laddplatser"
    try:
        ch.delete_charger(conn, ch.ALL_ID)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")


def test_price_models(conn):
    from datetime import time as dtime
    d = datetime.now(TZ).date()
    add_prices(conn, "SE3", d, lambda h: 10 if h < 12 else 30)                # day average 20 öre
    spot = charger(conn, area="SE3", vat=0, fees=[])
    daily = charger(conn, area="SE3", vat=0, fees=[], pricing="daily")
    fixed = charger(conn, area="SE3", vat=25, fees=[{"name": "net", "ore": 40, "vat": False}], pricing="fixed", fixed_ore=80)
    at = lambda s, h: next(x for x in ch.day_slots(conn, s, d) if datetime.fromtimestamp(x[0], TZ).hour == h)
    assert at(spot, 1)[3] == 0.10 and at(spot, 13)[3] == 0.30
    assert round(at(daily, 1)[3], 4) == 0.20 and round(at(daily, 13)[3], 4) == 0.20
    assert at(fixed, 1)[3] == (80 * 1.25 + 40) / 100
    # a 2-hour night session: spot pays 0,10, daily pays the day average 0,20, fixed pays 1,40
    start = datetime.combine(d, dtime(1), tzinfo=TZ)
    # compared with: spot -> day average, daily -> 15-min spot, fixed -> day average spot (same fees and VAT)
    for s, kr, cmp, cmp_kr in ((spot, 0.1, "daily", 0.2), (daily, 0.2, "spot", 0.1), (fixed, 1.4, "daily", (20 * 1.25 + 40) / 100)):
        ch.add_session(conn, s["id"], start, start + timedelta(hours=2), 10)
        (x,), _ = ch.sessions(conn, s["id"])
        assert x["avg"] == kr and x["compare"] == cmp and x["compare_avg"] == round(cmp_kr, 3)
        assert x["saving"] == round((cmp_kr - kr) * 10, 2)
    try:
        ch.update_charger(conn, spot["id"], {"pricing": "monthly"}, None)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError")
