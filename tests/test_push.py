import json
from datetime import datetime, timedelta

import charging as ch
import push
from conftest import TZ, add_prices

SUB = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "BPkey", "auth": "authkey"}}


def test_vapid_keys_are_created_once(conn):
    priv, pub = push.keys()
    assert open(priv).read().startswith("-----BEGIN PRIVATE KEY") and len(pub) > 80
    assert push.keys() == (priv, pub)


def test_subscribe_validation(conn):
    cid = ch.create_charger(conn, {"name": "Home"})
    assert push.subscribe(conn, cid, SUB, ["tomorrow", "bogus"]) == ["tomorrow"]
    assert push.topics_for(conn, cid, SUB["endpoint"]) == ["tomorrow"]
    for bad in ({"endpoint": "http://x", "keys": SUB["keys"]}, {"endpoint": "https://x"}):
        try:
            push.subscribe(conn, cid, bad, ["cheap"])
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError")
    assert push.subscribe(conn, cid, SUB, []) == [] and push.topics_for(conn, cid, SUB["endpoint"]) == []


def test_tick_sends_tomorrow_once_and_cheap_on_crossing(conn, monkeypatch):
    import pywebpush
    sent = []
    monkeypatch.setattr(pywebpush, "webpush", lambda info, data, **k: sent.append(json.loads(data)))
    now = datetime.now(TZ).replace(hour=14, minute=5, second=0, microsecond=0)
    add_prices(conn, "SE3", now.date(), lambda h: 10)                       # 0,10 kr: below green
    add_prices(conn, "SE3", now.date() + timedelta(days=1), lambda h: 20)
    cid = ch.create_charger(conn, {"name": "Home", "area": "SE3", "vat": 0, "fees": []})
    ch.set_public(conn, cid, True)
    push.subscribe(conn, cid, SUB, ["tomorrow", "cheap"])
    out = push.tick(conn, now)
    assert sorted(t for _c, t, n in out if n == 1) == ["cheap", "tomorrow"]
    assert any(m["body"].startswith("🟢 Imorgon 0,20 kr/kWh") for m in sent) and all(m["title"] == "Home" for m in sent)
    assert push.tick(conn, now + timedelta(minutes=1)) == []                # nothing repeats


def test_gone_subscription_is_removed(conn, monkeypatch):
    import pywebpush

    class Gone:
        status_code = 410

    def fail(*a, **k):
        raise pywebpush.WebPushException("gone", response=Gone())
    monkeypatch.setattr(pywebpush, "webpush", fail)
    cid = ch.create_charger(conn, {"name": "Home"})
    push.subscribe(conn, cid, SUB, ["tomorrow"])
    assert push.send(conn, cid, "tomorrow", "t", "b", "/") == 0
    assert conn.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 0


def test_one_browser_can_follow_several_pages(conn):
    a = ch.create_charger(conn, {"name": "Home"})
    push.subscribe(conn, a, SUB, ["tomorrow"])
    push.subscribe(conn, ch.ALL_ID, SUB, ["cheap"])
    assert push.topics_for(conn, a, SUB["endpoint"]) == ["tomorrow"] and push.topics_for(conn, ch.ALL_ID, SUB["endpoint"]) == ["cheap"]
    push.unsubscribe(conn, SUB["endpoint"], ch.ALL_ID)
    assert push.topics_for(conn, a, SUB["endpoint"]) == ["tomorrow"] and push.topics_for(conn, ch.ALL_ID, SUB["endpoint"]) == []


def test_old_push_table_is_migrated(tmp_path):
    import sqlite3
    import db
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.execute("""CREATE TABLE push_subs (id INTEGER PRIMARY KEY AUTOINCREMENT, charger_id INTEGER NOT NULL,
                 endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL, topics TEXT NOT NULL,
                 created_at INTEGER NOT NULL, last_ok INTEGER, fails INTEGER NOT NULL DEFAULT 0)""")
    c.execute("INSERT INTO push_subs (charger_id, endpoint, p256dh, auth, topics, created_at) VALUES (1, 'https://x/1', 'a', 'b', '[\"cheap\"]', 1)")
    c.commit(); c.close()
    c = db.connect(path)
    assert c.execute("SELECT charger_id, endpoint FROM push_subs").fetchall() == [(1, "https://x/1")]
    push.subscribe(c, ch.ALL_ID, {"endpoint": "https://x/1", "keys": {"p256dh": "a", "auth": "b"}}, ["cheap"])
    assert c.execute("SELECT COUNT(*) FROM push_subs").fetchone()[0] == 2
    c.close()


def test_compare_tick(conn, monkeypatch):
    import pywebpush
    sent = []
    monkeypatch.setattr(pywebpush, "webpush", lambda info, data, **k: sent.append(json.loads(data)))
    now = datetime.now(TZ).replace(hour=14, minute=5, second=0, microsecond=0)
    for area, today, tomorrow in (("SE3", 100, 30), ("SE4", 10, 20)):
        add_prices(conn, area, now.date(), lambda h, v=today: v)
        add_prices(conn, area, now.date() + timedelta(days=1), lambda h, v=tomorrow: v)
    a = ch.create_charger(conn, {"name": "Home", "area": "SE3", "vat": 0, "fees": []})
    b = ch.create_charger(conn, {"name": "Cabin", "area": "SE4", "vat": 0, "fees": []})
    ch.set_compare(conn, [a, b], True)
    push.subscribe(conn, ch.ALL_ID, SUB, ["tomorrow", "cheap"])
    out = push.tick(conn, now)
    assert sorted(t for c, t, n in out if c == ch.ALL_ID and n == 1) == ["cheap", "tomorrow"]
    bodies = [m["body"] for m in sent]
    assert any(x.startswith("🟢 Imorgon billigast: Cabin 0,20") and "Home 0,30" in x for x in bodies)
    assert any(x.startswith("🟢 Billigast nu: Cabin 0,10") and "Home 1,00" in x for x in bodies)
    assert push.tick(conn, now + timedelta(minutes=1)) == []
    ch.set_compare(conn, enabled=False)                                     # link off: nothing is sent
    assert push.tick_compare(conn, now + timedelta(days=1)) == []
