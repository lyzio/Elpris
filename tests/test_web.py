import importlib

import pytest


@pytest.fixture()
def client(conn, monkeypatch):
    monkeypatch.setenv("CHARGING_PIN", "123456")
    monkeypatch.setenv("COOKIE_SECURE", "0")
    import charging_web
    importlib.reload(charging_web)
    import app as app_module
    importlib.reload(app_module)
    return app_module.app.test_client()


H = {"X-Elpris": "1"}


def login(c, pin="123456"):
    return c.post("/charging/login", json={"pin": pin}, headers=H)


def test_public_pages(client):
    for url in ("/", "/analysis", "/api/prices?view=daily", "/api/analysis?area=SE3", "/healthz"):
        assert client.get(url).status_code == 200, url


def test_page_is_never_cached(client):
    assert client.get("/charging").headers["Cache-Control"] == "no-store"
    login(client)
    assert client.get("/charging").headers["Cache-Control"] == "no-store"


def test_pin_lockout_and_csrf(client):
    assert client.get("/charging/api/chargers").status_code == 401
    assert client.post("/charging/login", json={"pin": "123456"}).status_code == 403   # no CSRF header
    for _ in range(5):
        assert login(client, "000000").status_code == 401
    assert login(client).status_code == 429                                           # locked, even with the right PIN


def test_chargers_and_rules(client):
    assert login(client).status_code == 200
    first = client.get("/charging/api/chargers").get_json()["chargers"]
    assert len(first) == 1
    cid = client.post("/charging/api/chargers", json={"name": "Cabin", "copy_from": first[0]["id"]}, headers=H).get_json()["id"]
    assert client.put(f"/charging/api/c/{cid}", json={"area": "SE1", "vat": 25}, headers=H).get_json()["charger"]["area"] == "SE1"
    assert client.put(f"/charging/api/c/{cid}", json={"area": "XX"}, headers=H).status_code == 400
    rid = client.post(f"/charging/api/c/{cid}/rules", json={"trigger": "published"}, headers=H).get_json()["id"]
    assert [r["id"] for r in client.get(f"/charging/api/c/{cid}/rules").get_json()["rules"]] == [rid]
    assert client.get(f"/charging/api/c/{first[0]['id']}/rules").get_json()["rules"] == []
    # a rule can't be reached through another charger
    assert client.delete(f"/charging/api/c/{first[0]['id']}/rules/{rid}", headers=H).status_code == 404
    assert client.delete(f"/charging/api/c/{cid}", headers=H).status_code == 200
    assert client.delete(f"/charging/api/c/{first[0]['id']}", headers=H).status_code == 400      # last one stays
    assert client.get("/ladd").status_code == 301


def test_map_endpoints(client, monkeypatch):
    import mapdata
    assert client.get("/map").status_code == 200
    d = client.get("/api/map/day?date=2026-12-02").get_json()
    assert len(d["hours"]) == 24 and set(d["prices"]) >= {"SE1", "SE4", "DE_LU"}

    sample = {"station": [
        {"key": "1", "name": "A", "latitude": 59.3, "longitude": 18.0, "value": [{"date": 1796000000000, "value": "4.5", "quality": "G"}]},
        {"key": "2", "name": "B", "latitude": 55.6, "longitude": 13.0, "value": []},
    ]}

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return sample
    monkeypatch.setattr(mapdata.requests, "get", lambda *a, **k: R())
    mapdata._cache.clear()
    st = client.get("/api/map/smhi?kind=wind").get_json()["stations"]
    assert st == [{"key": "1", "name": "A", "lat": 59.3, "lon": 18.0, "value": 4.5, "time": 1796000000, "quality": "G", "dir": 4.5}]


def test_sessions_api(client):
    login(client)
    cid = client.get("/charging/api/chargers").get_json()["chargers"][0]["id"]
    r = client.post(f"/charging/api/c/{cid}/sessions", json={"date": "2026-11-10", "start": "22:00", "end": "06:00", "kwh": 30}, headers=H)
    sid = r.get_json()["id"]
    (x,) = client.get(f"/charging/api/c/{cid}/sessions?days=0").get_json()["sessions"]
    assert x["end"] - x["start"] == 8 * 3600 and x["from"] == "22:00"
    assert client.post(f"/charging/api/c/{cid}/sessions", json={"date": "2026-11-10", "start": "x"}, headers=H).status_code == 400
    assert client.get(f"/charging/api/c/{cid}/sessions.csv").data.startswith(b"start;end;kwh")
    assert client.delete(f"/charging/api/c/{cid}/sessions/{sid}", headers=H).status_code == 200


def test_mix_api(client):
    d = client.get("/api/mix?view=daily&zone=SE").get_json()
    assert d["groups"] == [] and len(d["labels"]) == 30
    assert client.get("/api/mix?view=daily&zone=XX").status_code == 400


def test_forecast_api_without_data(client):
    d = client.get("/api/forecast?zone=SE3").get_json()
    assert d["forecast"] == [] and d["unit"] and d["message"]
    login(client)
    cid = client.get("/charging/api/chargers").get_json()["chargers"][0]["id"]
    assert client.get(f"/charging/api/c/{cid}/forecast").status_code == 200


def test_forecast_history_api_empty(client):
    d = client.get("/api/forecast/history?zone=SE3&days=30").get_json()
    assert d["stats"] == [] and d["series"] == [] and d["first_saved"] is None


def test_forecast_history_scores_tomorrows_known_prices(client):
    """A forecast saved yesterday for tomorrow can be checked as soon as tomorrow's day-ahead prices are out."""
    from datetime import datetime, timedelta
    import db
    from conftest import add_prices, TZ
    conn = db.connect()
    now = datetime.now(TZ)
    tomorrow = now.date() + timedelta(days=1)
    add_prices(conn, "SE3", tomorrow, lambda h: 100)
    noon = int(datetime.combine(tomorrow, datetime.min.time(), tzinfo=TZ).timestamp()) + 12 * 3600
    with conn:
        conn.execute("INSERT INTO forecast_history (area, issued_day, ts, days_ahead, p10, p50, p90) VALUES ('SE3', ?, ?, 2, 500, 900, 1500)",
                     ((now.date() - timedelta(days=1)).isoformat(), noon))
    d = client.get("/api/forecast/history?zone=SE3&days=30").get_json()
    assert d["stats"] == [{"days_ahead": 2, "hours": 1, "mae": 10.0, "bias": -10.0, "band_hit": 1.0}]
    assert any(x["ts"] == noon and x["p50"] == 90.0 and x["actual"] == 100.0 for x in d["series"])


def test_default_area_is_used(client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(app_module, "DEFAULT_AREA", "SE4")
    assert b'state.fcZone = AREAS[params.get("fz")] ? params.get("fz") : "SE4"' in client.get("/").data
    assert b': "SE4",' in client.get("/analysis").data


def test_all_chargers_api(client):
    login(client)
    d = client.get("/charging/api/chargers").get_json()
    assert d["all"]["id"] == 0 and d["presets_all"]
    assert client.put("/charging/api/c/0", json={"targets": ["json://x"], "area": "SE9"}, headers=H).get_json()["charger"]["targets"] == ["json://x"]
    rid = client.post("/charging/api/c/0/rules", json={"trigger": "published", "metric": "avg"}, headers=H).get_json()["id"]
    assert [r["id"] for r in client.get("/charging/api/c/0/rules").get_json()["rules"]] == [rid]
    assert client.delete("/charging/api/c/0", headers=H).status_code == 400


def test_public_charger_page(client):
    login(client)
    cid = client.get("/charging/api/chargers").get_json()["chargers"][0]["id"]
    token = client.post(f"/charging/api/c/{cid}/public", json={"enabled": True}, headers=H).get_json()["public_token"]
    assert len(token) >= 12
    anon = client.application.test_client()                       # no login
    assert anon.get(f"/p/{token}").status_code == 200
    d = anon.get(f"/p/{token}/data").get_json()
    assert set(d) == {"name", "area", "thresholds", "now", "current", "today", "tomorrow"}   # no fees, targets or token
    assert anon.get("/p/not-a-real-token-xx").status_code == 404
    # a copied charger doesn't share the link; a new link kills the old one; off = gone
    cid2 = client.post("/charging/api/chargers", json={"name": "Copy", "copy_from": cid}, headers=H).get_json()["id"]
    assert [c for c in client.get("/charging/api/chargers").get_json()["chargers"] if c["id"] == cid2][0]["public_token"] == ""
    new = client.post(f"/charging/api/c/{cid}/public", json={"enabled": True, "regenerate": True}, headers=H).get_json()["public_token"]
    assert new != token and anon.get(f"/p/{token}").status_code == 404 and anon.get(f"/p/{new}").status_code == 200
    client.post(f"/charging/api/c/{cid}/public", json={"enabled": False}, headers=H)
    assert anon.get(f"/p/{new}/data").status_code == 404
    # the token can't be set through normal settings
    client.put(f"/charging/api/c/{cid}", json={"public_token": "abcdefghijklmnop"}, headers=H)
    assert anon.get("/p/abcdefghijklmnop").status_code == 404


def test_public_widget(client):
    login(client)
    cid = client.get("/charging/api/chargers").get_json()["chargers"][0]["id"]
    token = client.post(f"/charging/api/c/{cid}/public", json={"enabled": True}, headers=H).get_json()["public_token"]
    anon = client.application.test_client()
    r = anon.get(f"/p/{token}/widget")
    assert r.status_code == 200 and b"Imorgon" in r.data and b"/charging" not in r.data
    client.post(f"/charging/api/c/{cid}/public", json={"enabled": False}, headers=H)
    assert anon.get(f"/p/{token}/widget").status_code == 404


def test_public_push_endpoints(client, monkeypatch):
    import pywebpush
    monkeypatch.setattr(pywebpush, "webpush", lambda *a, **k: None)
    login(client)
    cid = client.get("/charging/api/chargers").get_json()["chargers"][0]["id"]
    token = client.post(f"/charging/api/c/{cid}/public", json={"enabled": True}, headers=H).get_json()["public_token"]
    anon = client.application.test_client()
    sw = anon.get("/p/sw.js")
    assert sw.status_code == 200 and sw.headers["Service-Worker-Allowed"] == "/p/" and b"showNotification" in sw.data
    m = anon.get(f"/p/{token}/manifest.webmanifest?start=widget").get_json()
    assert m["start_url"] == f"/p/{token}/widget" and m["display"] == "standalone" and len(m["icons"]) == 3
    assert len(anon.get(f"/p/{token}/push").get_json()["publicKey"]) > 80
    sub = {"endpoint": "https://push.example/1", "keys": {"p256dh": "a", "auth": "b"}}
    assert anon.post(f"/p/{token}/push", json={"subscription": sub, "topics": ["cheap"]}).status_code == 403   # needs header
    assert anon.post(f"/p/{token}/push", json={"subscription": sub, "topics": ["cheap"], "test": True}, headers=H).get_json()["topics"] == ["cheap"]
    assert anon.get(f"/p/{token}/push?endpoint=https://push.example/1").get_json()["topics"] == ["cheap"]
    assert anon.delete(f"/p/{token}/push", json={"endpoint": "https://push.example/1"}, headers=H).get_json()["topics"] == []
    assert anon.get("/p/nonexistent-token-x/push").status_code == 404
    assert b"manifest.webmanifest" in anon.get(f"/p/{token}").data and b"ElprisPush" in anon.get(f"/p/{token}/widget").data


def test_public_compare_page(client, monkeypatch):
    import pywebpush
    monkeypatch.setattr(pywebpush, "webpush", lambda *a, **k: None)
    login(client)
    a = client.get("/charging/api/chargers").get_json()["chargers"][0]["id"]
    b = client.post("/charging/api/chargers", json={"name": "Cabin", "copy_from": a}, headers=H).get_json()["id"]
    c = client.post("/charging/api/chargers", json={"name": "Work"}, headers=H).get_json()["id"]
    d = client.post("/charging/api/compare", json={"ids": [b, a, 999], "enabled": True}, headers=H).get_json()
    assert sorted(d["ids"]) == sorted([a, b]) and len(d["token"]) >= 12
    token = d["token"]
    assert client.get("/charging/api/chargers").get_json()["all"]["compare_token"] == token
    anon = client.application.test_client()
    assert anon.post("/charging/api/compare", json={"enabled": True}, headers=H).status_code == 401
    page = anon.get(f"/p/{token}")
    assert page.status_code == 200 and b"chart.umd" in page.data and b"/charging" not in page.data
    assert b"Laddplats" in anon.get(f"/p/{token}/widget").data
    data = anon.get(f"/p/{token}/data").get_json()
    assert [x["id"] for x in data["chargers"]] == [a, b] and set(data["best"]) == {"now", "today", "tomorrow", "window1", "window4"}
    assert all("fees" not in x and "targets" not in x and "public_token" not in x for x in data["chargers"])
    assert anon.get(f"/p/{token}/manifest.webmanifest").get_json()["short_name"] == "Jämför"
    sub = {"endpoint": "https://push.example/c", "keys": {"p256dh": "a", "auth": "b"}}
    assert anon.post(f"/p/{token}/push", json={"subscription": sub, "topics": ["tomorrow"], "test": True}, headers=H).get_json()["topics"] == ["tomorrow"]
    assert anon.get(f"/p/{token}/push?endpoint=https://push.example/c").get_json()["topics"] == ["tomorrow"]
    # deleting a charger drops it; a new link kills the old one; off = gone
    client.delete(f"/charging/api/c/{b}", headers=H)
    assert [x["id"] for x in anon.get(f"/p/{token}/data").get_json()["chargers"]] == [a]
    new = client.post("/charging/api/compare", json={"enabled": True, "regenerate": True}, headers=H).get_json()["token"]
    assert anon.get(f"/p/{token}").status_code == 404 and anon.get(f"/p/{new}").status_code == 200
    client.post("/charging/api/compare", json={"enabled": False}, headers=H)
    assert anon.get(f"/p/{new}/data").status_code == 404
    assert c
