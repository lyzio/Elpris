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
