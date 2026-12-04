"""
Web push for the public charger pages (no account, no app store): visitors of /p/<token> can subscribe their
browser to "tomorrow's price is out" and "cheap right now" for that charger. Works in Chrome/Edge/Firefox
and on iPhone (iOS 16.4+) when the page has been added to the home screen.

VAPID keys are generated once and kept next to the database (vapid_private.pem / vapid_public.txt).
"""
import base64
import json
import logging
import os
import time
from datetime import datetime, timedelta

import charging as ch
import db

TOPICS = ("tomorrow", "cheap")
MAX_SUBS_PER_CHARGER = 100
SUBJECT = os.environ.get("VAPID_SUBJECT", "https://github.com/lyzio/Elpris")
log = logging.getLogger("push")


def _paths():
    base = os.path.dirname(db.DB_PATH) or "."
    return os.path.join(base, "vapid_private.pem"), os.path.join(base, "vapid_public.txt")


def keys():
    """(private_pem_path, public_key_b64url), generating them once (safe if several processes start at once)."""
    priv, pub = _paths()
    if not os.path.exists(pub):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        try:
            fd = os.open(priv, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
            with open(pub + ".tmp", "w") as f:
                f.write(base64.urlsafe_b64encode(raw).rstrip(b"=").decode())
            os.replace(pub + ".tmp", pub)
        except FileExistsError:
            pass
    for _ in range(50):
        if os.path.exists(pub):
            with open(pub) as f:
                return priv, f.read().strip()
        time.sleep(0.05)
    raise RuntimeError("VAPID public key missing")


def subscribe(conn, charger_id, sub: dict, topics):
    endpoint = str(sub.get("endpoint") or "")
    k = sub.get("keys") or {}
    if not endpoint.startswith("https://") or len(endpoint) > 2000 or not k.get("p256dh") or not k.get("auth"):
        raise ValueError("invalid subscription")
    topics = sorted({t for t in topics if t in TOPICS})
    if not topics:
        unsubscribe(conn, endpoint, charger_id)
        return []
    exists = conn.execute("SELECT 1 FROM push_subs WHERE endpoint=? AND charger_id=?", (endpoint, charger_id)).fetchone()
    if not exists and conn.execute("SELECT COUNT(*) FROM push_subs WHERE charger_id=?", (charger_id,)).fetchone()[0] >= MAX_SUBS_PER_CHARGER:
        raise ValueError("too many subscriptions for this charger")
    with conn:
        conn.execute(
            """INSERT INTO push_subs (charger_id, endpoint, p256dh, auth, topics, created_at) VALUES (?,?,?,?,?,?)
               ON CONFLICT(charger_id, endpoint) DO UPDATE SET p256dh=excluded.p256dh,
                 auth=excluded.auth, topics=excluded.topics, fails=0""",
            (charger_id, endpoint, k["p256dh"], k["auth"], json.dumps(topics), int(time.time())))
    return topics


def unsubscribe(conn, endpoint, charger_id=None):
    """Stop one page's notifications for this browser (or every page, without charger_id)."""
    with conn:
        if charger_id is None:
            conn.execute("DELETE FROM push_subs WHERE endpoint=?", (endpoint,))
        else:
            conn.execute("DELETE FROM push_subs WHERE endpoint=? AND charger_id=?", (endpoint, charger_id))


def topics_for(conn, charger_id, endpoint):
    row = conn.execute("SELECT topics FROM push_subs WHERE endpoint=? AND charger_id=?", (endpoint, charger_id)).fetchone()
    return json.loads(row[0]) if row else []


def send(conn, charger_id, topic, title, body, url, test_endpoint=None):
    """Push to every subscriber of `topic` for this charger. Gone subscriptions (404/410) are removed."""
    from pywebpush import WebPushException, webpush
    priv, _pub = keys()
    q = "SELECT id, endpoint, p256dh, auth, topics FROM push_subs WHERE charger_id=?"
    args = [charger_id]
    if test_endpoint:
        q += " AND endpoint=?"
        args.append(test_endpoint)
    sent = 0
    for sid, endpoint, p256dh, auth, topics in conn.execute(q, args).fetchall():
        if not test_endpoint and topic not in json.loads(topics):
            continue
        payload = json.dumps({"title": title, "body": body, "url": url, "tag": f"elpris-{charger_id}-{topic}"})
        try:
            webpush({"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}, payload,
                    vapid_private_key=priv, vapid_claims={"sub": SUBJECT}, ttl=6 * 3600, timeout=15)
            with conn:
                conn.execute("UPDATE push_subs SET last_ok=?, fails=0 WHERE id=?", (int(time.time()), sid))
            sent += 1
        except WebPushException as exc:
            status = getattr(exc.response, "status_code", None)
            with conn:
                if status in (404, 410):                                # browser gone: every page it followed
                    conn.execute("DELETE FROM push_subs WHERE endpoint=?", (endpoint,))
                else:
                    conn.execute("UPDATE push_subs SET fails=fails+1 WHERE id=?", (sid,))
                    conn.execute("DELETE FROM push_subs WHERE id=? AND fails >= 20", (sid,))
            log.warning("push to charger %s failed (%s): %s", charger_id, status, str(exc)[:200])
        except Exception as exc:                                       # noqa: BLE001 - network etc., try again next time
            log.warning("push to charger %s failed: %s", charger_id, exc)
    return sent


def _state(conn, cid, key):
    row = conn.execute("SELECT value FROM push_state WHERE charger_id=? AND key=?", (cid, key)).fetchone()
    return row[0] if row else None


def _set_state(conn, cid, key, value):
    with conn:
        conn.execute("INSERT OR REPLACE INTO push_state (charger_id, key, value) VALUES (?,?,?)", (cid, key, value))


def tick(conn, now=None, base_url=""):
    """Check every public charger that has subscribers. Returns [(charger_id, topic, sent)]."""
    now = now or datetime.now(ch.TZ)
    have = {cid for (cid,) in conn.execute("SELECT DISTINCT charger_id FROM push_subs")}
    done = []
    for s in ch.chargers(conn).values():
        if s["id"] not in have or not s.get("public_token"):
            continue
        url = f"{base_url}/p/{s['public_token']}"
        # tomorrow's prices published
        tomorrow = now.date() + timedelta(days=1)
        if _state(conn, s["id"], "tomorrow") != tomorrow.isoformat():
            sl = ch.day_slots(conn, s, tomorrow)
            if ch.covers_day(sl, tomorrow):
                a = ch.avg(sl)
                lo, hi = min(sl, key=lambda x: x[3]), max(sl, key=lambda x: x[3])
                body = (f"{ch.emoji(a, s)} Imorgon {ch.fmt(a)} kr/kWh i snitt · lägst {ch.fmt(lo[3])} kl {ch.hhmm(lo[0])}"
                        f" · högst {ch.fmt(hi[3])} kl {ch.hhmm(hi[0])}")
                done.append((s["id"], "tomorrow", send(conn, s["id"], "tomorrow", s["name"], body, url)))
                _set_state(conn, s["id"], "tomorrow", tomorrow.isoformat())
        # cheap right now: below the green threshold, once per crossing
        cur = next((x for x in ch.slots(conn, s, now - timedelta(hours=2), now + timedelta(hours=1))
                    if x[0] <= now.timestamp() < x[1]), None)
        if cur:
            cheap = cur[3] < s["thresholds"]["green"]
            was = _state(conn, s["id"], "cheap") == "1"
            if cheap and not was:
                body = f"🟢 Billigt nu: {ch.fmt(cur[3])} kr/kWh ({ch.hhmm(cur[0])}–{ch.hhmm(cur[1])})"
                done.append((s["id"], "cheap", send(conn, s["id"], "cheap", s["name"], body, url)))
            if cheap != was:
                _set_state(conn, s["id"], "cheap", "1" if cheap else "0")
    if ch.ALL_ID in have:
        done += tick_compare(conn, now, base_url)
    return done


def _current(conn, s, now):
    return next((x for x in ch.slots(conn, s, now - timedelta(hours=2), now + timedelta(hours=1))
                 if x[0] <= now.timestamp() < x[1]), None)


def tick_compare(conn, now, base_url=""):
    """Compare page: tomorrow's ranking once all chosen chargers have prices, and "cheapest now" when a site turns green."""
    token = ch.get_all(conn)["compare_token"]
    lst = ch.compare_chargers(conn)
    if not token or not lst:
        return []
    cid, title, url, done = ch.ALL_ID, ch.COMPARE_NAME, f"{base_url}/p/{token}", []
    tomorrow = now.date() + timedelta(days=1)
    if _state(conn, cid, "tomorrow") != tomorrow.isoformat():
        days = [(s, ch.day_slots(conn, s, tomorrow)) for s in lst]
        if all(ch.covers_day(sl, tomorrow) for _s, sl in days):
            ranked = sorted(((ch.avg(sl), s["name"], s, sl) for s, sl in days), key=lambda r: r[:2])
            a, name, s, sl = ranked[0]
            lo = min(sl, key=lambda x: x[3])
            body = f"{ch.emoji(a, s)} Imorgon billigast: {name} {ch.fmt(a)} kr/kWh i snitt, lägst {ch.fmt(lo[3])} kl {ch.hhmm(lo[0])}"
            if len(ranked) > 1:
                body += " · " + " · ".join(f"{n} {ch.fmt(v)}" for v, n, _s, _sl in ranked[1:])
            done.append((cid, "tomorrow", send(conn, cid, "tomorrow", title, body, url)))
            _set_state(conn, cid, "tomorrow", tomorrow.isoformat())
    # cheap now: some site is below its green level; fire when that set changes from empty to non-empty
    cur = [(x[3], s["name"], x, s) for s in lst if (x := _current(conn, s, now))]
    green = sorted((c for c in cur if c[0] < c[3]["thresholds"]["green"]), key=lambda c: c[:2])
    was = _state(conn, cid, "cheap") == "1"
    if green and not was:
        kr, name, x, _s = green[0]
        body = f"🟢 Billigast nu: {name} {ch.fmt(kr)} kr/kWh ({ch.hhmm(x[0])}–{ch.hhmm(x[1])})"
        others = [f"{n} {ch.fmt(v)}" for v, n, _x, _s in sorted(cur, key=lambda c: c[:2]) if n != name]
        if others:
            body += " · " + " · ".join(others)
        done.append((cid, "cheap", send(conn, cid, "cheap", title, body, url)))
    if bool(green) != was and cur:
        _set_state(conn, cid, "cheap", "1" if green else "0")
    return done
