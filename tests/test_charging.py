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
