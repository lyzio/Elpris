"""Private charging-price page at /charging, behind a 6-digit PIN."""
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, abort, current_app, jsonify, make_response, redirect, render_template, request, session

import charging as ch
from db import DB_PATH

bp = Blueprint("charging", __name__, url_prefix="/charging")

PIN = (os.environ.get("CHARGING_PIN") or os.environ.get("LADD_PIN") or "").strip()
IP_MAX_FAILS, IP_WINDOW = 5, 15 * 60          # per IP: 5 wrong PINs per 15 minutes
GLOBAL_MAX_FAILS, GLOBAL_WINDOW = 30, 3600    # everyone together: 30 wrong PINs per hour


def secret_key():
    """SECRET_KEY from the environment, or one generated once and kept next to the database."""
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = os.path.join(os.path.dirname(DB_PATH) or ".", "secret_key")
    try:
        # O_EXCL: if two gunicorn workers start at once, only one writes; the other reads its key
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    for _ in range(50):
        with open(path) as f:
            key = f.read().strip()
        if key:
            return key
        time.sleep(0.05)
    raise RuntimeError(f"empty secret key file {path}")


def setup(app, db, areas, unit):
    app.secret_key = secret_key()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(days=int(os.environ.get("SESSION_DAYS", "30"))),
    )
    bp.db = db
    bp.areas = areas
    bp.unit = unit
    app.register_blueprint(bp)
    app.register_blueprint(pub)

    @app.route("/ladd")                            # old address
    def _old_ladd():
        return redirect("/charging", code=301)


def authed():
    return bool(PIN) and session.get("charging") == _pin_tag()


def _pin_tag():
    # changes when the PIN changes, so a new PIN logs out every device
    return hmac.new(current_app.secret_key.encode(), PIN.encode(), "sha256").hexdigest()[:16]


def api(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not authed():
            return jsonify(error="login required"), 401
        if request.method != "GET" and request.headers.get("X-Elpris") != "1":
            abort(403)                                   # CSRF guard, together with SameSite=Strict
        try:
            return f(*a, **kw)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except LookupError as exc:
            return jsonify(error=str(exc)), 404
    return wrapper


# ---------------- pages + auth ----------------

@bp.route("")
@bp.route("/")
def page():
    if not PIN:
        resp = make_response(render_template("charging_login.html", configured=False), 503)
    elif not authed():
        resp = make_response(render_template("charging_login.html", configured=True))
    else:
        resp = make_response(render_template("charging.html", areas=bp.areas, unit=bp.unit))
    # The same URL shows either the PIN box or the page, so the browser must never reuse a stored copy.
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/login", methods=["POST"])
def login():
    if not PIN:
        abort(503)
    if request.headers.get("X-Elpris") != "1":
        abort(403)
    conn = bp.db()
    ip = request.remote_addr or "?"
    now = int(time.time())
    conn.execute("DELETE FROM auth_fail WHERE ts < ?", (now - GLOBAL_WINDOW,))
    ip_fails = conn.execute("SELECT COUNT(*), MIN(ts) FROM auth_fail WHERE ip=? AND ts >= ?",
                            (ip, now - IP_WINDOW)).fetchone()
    all_fails = conn.execute("SELECT COUNT(*), MIN(ts) FROM auth_fail WHERE ts >= ?", (now - GLOBAL_WINDOW,)).fetchone()
    if ip_fails[0] >= IP_MAX_FAILS:
        return jsonify(error="locked", retry=ip_fails[1] + IP_WINDOW - now), 429
    if all_fails[0] >= GLOBAL_MAX_FAILS:
        return jsonify(error="locked", retry=all_fails[1] + GLOBAL_WINDOW - now), 429

    pin = str((request.get_json(silent=True) or {}).get("pin", ""))
    if len(pin) == 6 and pin.isdigit() and hmac.compare_digest(pin, PIN):
        with conn:
            conn.execute("DELETE FROM auth_fail WHERE ip=?", (ip,))
        session.clear()
        session.permanent = True
        session["charging"] = _pin_tag()
        return jsonify(ok=True)
    with conn:
        conn.execute("INSERT INTO auth_fail (ip, ts) VALUES (?, ?)", (ip, now))
    time.sleep(0.4)
    left = IP_MAX_FAILS - ip_fails[0] - 1
    return jsonify(error="wrong pin", left=max(left, 0)), 401


@bp.route("/logout", methods=["POST"])
def logout():
    if request.headers.get("X-Elpris") != "1":
        abort(403)
    session.clear()
    return jsonify(ok=True)


# ---------------- chargers ----------------

def _public(s):
    if s.get("all"):
        return {**s, "uses_env_targets": not s["targets"] and bool(ch.env_targets())}
    return {**s, "effective_targets": len(ch.targets(s)), "uses_env_targets": not s["targets"] and bool(ch.env_targets()),
            "example": {"spot": 50, "kr": round(ch.total_ore(50.0, s) / 100, 3)}}


@bp.route("/api/chargers", methods=["GET", "POST"])
@api
def chargers():
    conn = bp.db()
    if request.method == "POST":
        body = request.get_json(force=True)
        base = {}
        if body.get("copy_from"):
            base = ch.get_charger(conn, int(body["copy_from"]))
            base = {k: base[k] for k in ch.SETTING_KEYS}
        base["name"] = body.get("name") or "Charger"
        cid = ch.create_charger(conn, base, bp.areas)
        return jsonify(id=cid)
    ch.ensure_charger(conn)
    return jsonify(chargers=[_public(s) for s in ch.chargers(conn).values()], areas=list(bp.areas),
                   presets=ch.PRESETS, templates=ch.DEFAULT_TEMPLATES, all=_public(ch.get_all(conn)),
                   presets_all=ch.PRESETS_ALL, templates_all=ch.ALL_TEMPLATES)


@bp.route("/api/c/<int:cid>", methods=["PUT", "DELETE"])
@api
def charger_one(cid):
    conn = bp.db()
    if request.method == "DELETE":
        ch.get_charger(conn, cid)
        ch.delete_charger(conn, cid)
        return jsonify(ok=True)
    return jsonify(charger=_public(ch.update_charger(conn, cid, request.get_json(force=True), bp.areas)))


def _to_hours(sl):
    hours = {}
    for st, en, spot, kr in sl:
        h = hours.setdefault(st - st % 3600, [0.0, 0.0, 0])
        h[0] += spot * (en - st)
        h[1] += kr * (en - st)
        h[2] += en - st
    return [(h, h + 3600, v[0] / v[2], v[1] / v[2]) for h, v in sorted(hours.items())]


def _day_payload(conn, s, d, quarter):
    sl = ch.day_slots(conn, s, d)
    if not sl:
        return None
    # comparison line: spot per slot for daily/fixed chargers, the day's average for spot chargers (same fees and VAT)
    alt_model = "daily" if s.get("pricing", "spot") == "spot" else "spot"
    alt = ch.day_slots(conn, {**s, "pricing": alt_model}, d)
    if not quarter:                                       # aggregate to hours
        sl, alt = _to_hours(sl), _to_hours(alt)
    alt_by = {st: kr for st, _en, _sp, kr in alt}
    a = ch.avg(sl)
    lo, hi = min(sl, key=lambda x: x[3]), max(sl, key=lambda x: x[3])
    return {
        "date": d.isoformat(),
        "complete": ch.covers_day(sl, d),
        "compare": alt_model,
        "slots": [{"t": ch.hhmm(st), "ts": st, "end": en, "spot": round(spot, 2), "kr": round(kr, 3),
                   "alt": None if alt_by.get(st) is None else round(alt_by[st], 3),
                   "level": ch.level(kr, s)} for st, en, spot, kr in sl],
        "avg": round(a, 3), "avg_level": ch.level(a, s),
        "min": {"kr": round(lo[3], 3), "t": ch.hhmm(lo[0])},
        "max": {"kr": round(hi[3], 3), "t": ch.hhmm(hi[0])},
    }


@bp.route("/api/c/<int:cid>/overview")
@api
def overview(cid):
    conn = bp.db()
    s = ch.get_charger(conn, cid)
    now = datetime.now(ch.TZ)
    quarter = request.args.get("q") == "1"
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    cur = None
    for st, en, spot, kr in ch.slots(conn, s, now - timedelta(hours=2), now + timedelta(hours=1)):
        if st <= now.timestamp() < en:
            cur = {"kr": round(kr, 3), "spot": round(spot, 2), "level": ch.level(kr, s),
                   "from": ch.hhmm(st), "to": ch.hhmm(en)}
    sl = ch.slots(conn, s, now - timedelta(hours=1), now + timedelta(hours=36))
    windows = {}
    for h in (1, 3, 4):
        w = ch.cheapest_window(sl, h, int(now.timestamp()) - int(now.timestamp()) % 900, int(now.timestamp()) + 36 * 3600)
        if w:
            windows[h] = {"start": ch.hhmm(w[0]), "end": ch.hhmm(w[1]), "kr": round(w[2], 3),
                          "tomorrow": datetime.fromtimestamp(w[0], ch.TZ).date() != today}
    return jsonify(
        area=s["area"], thresholds=s["thresholds"], now=now.isoformat(), current=cur,
        today=_day_payload(conn, s, today, quarter), tomorrow=_day_payload(conn, s, tomorrow, quarter),
        windows=windows,
    )


@bp.route("/api/c/<int:cid>/history")
@api
def history(cid):
    conn = bp.db()
    s = ch.get_charger(conn, cid)
    days = max(int(request.args.get("days", "90")), 0)
    now = datetime.now(ch.TZ)
    start = ch.midnight(now.date() - timedelta(days=days - 1)) if days else datetime(2000, 1, 1, tzinfo=ch.TZ)
    if not days:
        first = conn.execute("SELECT MIN(start_ts) FROM prices WHERE area=?", (s["area"],)).fetchone()[0]
        start = datetime.fromtimestamp(first, ch.TZ) if first else now
    per_day = {}
    for st, en, _energy, kr in ch.slots(conn, s, start, ch.midnight(now.date() + timedelta(days=2))):   # follows the price model
        d = datetime.fromtimestamp(st, ch.TZ).date().isoformat()
        b = per_day.setdefault(d, [0.0, 0, kr, kr])
        b[0] += kr * (en - st)
        b[1] += en - st
        b[2] = min(b[2], kr)
        b[3] = max(b[3], kr)
    out = [{"date": d, "avg": round(b[0] / b[1], 3), "min": round(b[2], 3), "max": round(b[3], 3),
            "level": ch.level(b[0] / b[1], s)} for d, b in sorted(per_day.items())]
    total = sum(b[0] for b in per_day.values()) / max(sum(b[1] for b in per_day.values()), 1)
    return jsonify(days=out, avg=round(total, 3) if out else None, thresholds=s["thresholds"])


# ---------------- rules ----------------

@bp.route("/api/c/<int:cid>/rules", methods=["GET", "POST"])
@api
def rules_list(cid):
    conn = bp.db()
    ch.get_charger(conn, cid)
    if request.method == "POST":
        r = ch.clean_rule(request.get_json(force=True))
        with conn:
            cur = conn.execute("INSERT INTO charge_rules (charger_id, rule, enabled, created_at) VALUES (?, ?, 1, ?)",
                               (cid, json.dumps(r), int(time.time())))
        return jsonify(id=cur.lastrowid)
    return jsonify(rules=[{**r, "summary": ch.describe(r)} for r in ch.rules(conn, cid)])


def _rule(conn, cid, rid):
    r = next((x for x in ch.rules(conn, cid) if x["id"] == rid), None)
    if not r:
        abort(404)
    return r


@bp.route("/api/c/<int:cid>/rules/<int:rid>", methods=["PUT", "DELETE"])
@api
def rule_one(cid, rid):
    conn = bp.db()
    _rule(conn, cid, rid)
    with conn:
        if request.method == "DELETE":
            conn.execute("DELETE FROM charge_rules WHERE id=?", (rid,))
        else:
            body = request.get_json(force=True)
            if set(body) == {"enabled"}:
                conn.execute("UPDATE charge_rules SET enabled=? WHERE id=?", (int(bool(body["enabled"])), rid))
            else:
                r = ch.clean_rule(body)
                # reset de-duplication so an edited rule can fire again
                conn.execute("UPDATE charge_rules SET rule=?, last_key=NULL, last_state=0 WHERE id=?", (json.dumps(r), rid))
    return jsonify(ok=True)


@bp.route("/api/c/<int:cid>/preview", methods=["POST"])
@api
def preview(cid):
    conn = bp.db()
    r = ch.clean_rule(request.get_json(force=True))
    res = ch.evaluate(conn, ch.get_charger(conn, cid), r)
    return jsonify(rule=r, summary=ch.describe(r), **res)


@bp.route("/api/c/<int:cid>/rules/<int:rid>/test", methods=["POST"])
@api
def rule_test(cid, rid):
    conn = bp.db()
    s = ch.get_charger(conn, cid)
    r = _rule(conn, cid, rid)
    res = ch.evaluate(conn, s, r)
    text = res["text"] if res["available"] else f"(test) {res['text']}"
    ok, detail = ch.send(ch.targets(s), ch.title(s), "🧪 " + text)
    ch.log_send(conn, "test", cid, rid, ok, f"Test {r['name']}: {text}" + ("" if ok else f" — {detail}"))
    return jsonify(ok=ok, detail=detail, text=text, met=res.get("met"))


@bp.route("/api/c/<int:cid>/targets/test", methods=["POST"])
@api
def targets_test(cid):
    conn = bp.db()
    s = ch.get_charger(conn, cid)
    body = request.get_json(silent=True) or {}
    targets = [u for u in body.get("targets") or [] if u.strip()] or ch.targets(s)
    ok, detail = ch.send(targets, ch.title(s), f"🧪 Testmeddelande från Elpris ({s['name']})")
    ch.log_send(conn, "target-test", cid, None, ok, "Testmeddelande" + ("" if ok else f" — {detail}"))
    return jsonify(ok=ok, detail=detail)


@bp.route("/api/c/<int:cid>/log")
@api
def send_log(cid):
    conn = bp.db()
    rows = conn.execute("SELECT ts, rule_id, kind, ok, message FROM charge_log WHERE charger_id=? ORDER BY id DESC LIMIT 30",
                        (cid,)).fetchall()
    return jsonify(log=[{"at": datetime.fromtimestamp(ts, ch.TZ).strftime("%Y-%m-%d %H:%M"), "rule_id": rid,
                         "kind": k, "ok": bool(ok), "message": m} for ts, rid, k, ok, m in rows])


# ---------------- charging log ----------------

@bp.route("/api/c/<int:cid>/sessions", methods=["GET", "POST"])
@api
def sessions_list(cid):
    conn = bp.db()
    ch.get_charger(conn, cid)
    if request.method == "POST":
        b = request.get_json(force=True)
        try:
            start = datetime.fromisoformat(f"{b['date']}T{b['start']}").replace(tzinfo=ch.TZ)
            end = datetime.fromisoformat(f"{b['date']}T{b['end']}").replace(tzinfo=ch.TZ)
        except (KeyError, ValueError):
            raise ValueError("date, start and end are required (YYYY-MM-DD, HH:MM)")
        if end <= start:                                   # ended after midnight
            end += timedelta(days=1)
        sid = ch.add_session(conn, cid, start, end, b.get("kwh"), b.get("note"))
        return jsonify(id=sid)
    days = max(int(request.args.get("days", "365")), 0)
    since = int(time.time()) - days * 86400 if days else 0
    rows, months = ch.sessions(conn, cid, since)
    for r in rows:
        r["date"] = datetime.fromtimestamp(r["start"], ch.TZ).strftime("%Y-%m-%d")
        r["from"], r["to"] = ch.hhmm(r["start"]), ch.hhmm(r["end"])
    return jsonify(sessions=rows, months=months)


@bp.route("/api/c/<int:cid>/sessions/<int:sid>", methods=["DELETE"])
@api
def session_delete(cid, sid):
    conn = bp.db()
    with conn:
        n = conn.execute("DELETE FROM charge_sessions WHERE id=? AND charger_id=?", (sid, cid)).rowcount
    if not n:
        abort(404)
    return jsonify(ok=True)


@bp.route("/api/c/<int:cid>/sessions.csv")
def sessions_csv(cid):
    if not authed():
        abort(401)
    import csv
    import io
    conn = bp.db()
    rows, _m = ch.sessions(conn, cid)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["start", "end", "kwh", "cost_kr", "kr_per_kwh", "compared_with", "compared_kr_per_kwh", "saving_kr", "co2_kg", "note"])
    for r in rows:
        w.writerow([datetime.fromtimestamp(r["start"], ch.TZ).strftime("%Y-%m-%d %H:%M"),
                    datetime.fromtimestamp(r["end"], ch.TZ).strftime("%Y-%m-%d %H:%M"),
                    r["kwh"], r["cost"], r["avg"], r["compare"], r["compare_avg"], r["saving"], r["co2_kg"], r["note"]])
    resp = make_response(buf.getvalue())
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="elpris-charger-{cid}.csv"'
    return resp


@bp.route("/api/c/<int:cid>/forecast")
@api
def charger_forecast(cid):
    from app import forecast_payload
    conn = bp.db()
    s = ch.get_charger(conn, cid)
    out = forecast_payload(conn, s["area"], convert=lambda v: round(ch.total_ore(ch.energy_from_spot(v / 10, s), s) / 100, 3))
    for d in out["days"]:
        d["level"] = ch.level(d["p50"], s)
    return jsonify(out)


@bp.route("/api/c/<int:cid>/public", methods=["POST"])
@api
def charger_public(cid):
    conn = bp.db()
    b = request.get_json(force=True)
    token = ch.set_public(conn, cid, bool(b.get("enabled")), bool(b.get("regenerate")))
    return jsonify(public_token=token)


@bp.route("/api/compare", methods=["POST"])
@api
def compare_settings():
    """{ids?: [charger ids], enabled?: bool, regenerate?: bool} -> {ids, token}"""
    b = request.get_json(force=True)
    ids, token = ch.set_compare(bp.db(), b.get("ids"), b.get("enabled"), bool(b.get("regenerate")))
    return jsonify(ids=ids, token=token)


# ---------------- public page per charger (no PIN, opt-in, only today's and tomorrow's price) ----------------

pub = Blueprint("public", __name__, url_prefix="/p")


@pub.route("/sw.js")
def service_worker():
    """Served from /p/ so it can control every public charger page (scope /p/)."""
    with open(os.path.join(current_app.static_folder, "sw.js")) as f:
        resp = make_response(f.read())
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/p/"
    return resp


def _resolve(token):
    """A public token is either one charger's page or the compare page. Returns (charger, compare_list)."""
    conn = bp.db()
    s = ch.charger_by_token(conn, token)
    if s:
        return s, None
    lst = ch.compare_by_token(conn, token)
    if lst is None:
        abort(404)
    return None, lst


def _nocache(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@pub.route("/<token>/manifest.webmanifest")
def public_manifest(token):
    s, lst = _resolve(token)
    name, short = (f"Elpris – {s['name']}", s["name"][:12]) if s else (f"Elpris – {ch.COMPARE_NAME}", "Jämför")
    start = f"/p/{token}/widget" if request.args.get("start") == "widget" else f"/p/{token}"
    icon = lambda f, size, purpose="any": {"src": f"/static/icons/{f}", "sizes": size, "type": "image/png", "purpose": purpose}
    resp = jsonify(name=name, short_name=short, start_url=start, scope=f"/p/{token}",
                   id=start, display="standalone", background_color="#1E272E", theme_color="#1E272E", lang="sv",
                   icons=[icon("icon-192.png", "192x192"), icon("icon-512.png", "512x512"),
                          icon("icon-maskable-512.png", "512x512", "maskable")])
    resp.headers["Content-Type"] = "application/manifest+json"
    return resp


@pub.route("/<token>/push", methods=["GET", "POST", "DELETE"])
def public_push(token):
    """GET: VAPID key (+ topics for ?endpoint=). POST {subscription, topics}: subscribe. DELETE {endpoint}: stop."""
    import push
    conn = bp.db()
    s, _lst = _resolve(token)
    cid, name = (s["id"], s["name"]) if s else (ch.ALL_ID, ch.COMPARE_NAME)
    if request.method == "GET":
        ep = request.args.get("endpoint", "")
        return jsonify(publicKey=push.keys()[1], topics=push.topics_for(conn, cid, ep) if ep else [])
    if request.headers.get("X-Elpris") != "1":
        abort(403)
    b = request.get_json(force=True)
    try:
        if request.method == "DELETE":
            push.unsubscribe(conn, str(b.get("endpoint", "")), cid)
            return jsonify(topics=[])
        topics = push.subscribe(conn, cid, b.get("subscription") or {}, b.get("topics") or [])
        if topics and b.get("test"):
            push.send(conn, cid, "test", name, "🔔 Notiser är på för " + name, f"/p/{token}",
                      test_endpoint=b["subscription"]["endpoint"])
        return jsonify(topics=topics)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@pub.route("/<token>")
def public_page(token):
    s, lst = _resolve(token)
    if s is None:
        return _nocache(make_response(render_template("compare.html", name=ch.COMPARE_NAME, token=token, manifest_q="")))
    return _nocache(make_response(render_template("public.html", name=s["name"], area=s["area"], token=token, manifest_q="")))


@pub.route("/<token>/widget")
def public_widget(token):
    s, lst = _resolve(token)
    if s is None:
        return _nocache(make_response(render_template("compare_widget.html", name=ch.COMPARE_NAME, token=token,
                                                      manifest_q="?start=widget")))
    return _nocache(make_response(render_template("widget.html", name=s["name"], token=token, manifest_q="?start=widget")))


def _public_day(conn, s, d):
    p = _day_payload(conn, s, d, False)
    if not p:
        return None
    return {k: p[k] for k in ("date", "complete", "avg", "avg_level", "min", "max")} | {
        "slots": [{k: x[k] for k in ("t", "ts", "end", "kr", "level")} for x in p["slots"]]}


def _current(conn, s, now):
    for st, en, _e, kr in ch.slots(conn, s, now - timedelta(hours=2), now + timedelta(hours=1)):
        if st <= now.timestamp() < en:
            return {"kr": round(kr, 3), "level": ch.level(kr, s), "from": ch.hhmm(st), "to": ch.hhmm(en)}
    return None


def compare_payload(conn, lst, now):
    """Today/tomorrow per charger plus where it's cheapest now, today, tomorrow and in the next 1 h / 4 h."""
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    start = int(now.timestamp()) - int(now.timestamp()) % 900
    rows, windows = [], {1: None, 4: None}
    for s in lst:
        row = {"id": s["id"], "name": s["name"], "area": s["area"], "pricing": s.get("pricing", "spot"),
               "thresholds": s["thresholds"], "current": _current(conn, s, now),
               "today": _public_day(conn, s, today), "tomorrow": _public_day(conn, s, tomorrow)}
        rows.append(row)
        sl = ch.slots(conn, s, now - timedelta(hours=1), now + timedelta(hours=36))
        for h in windows:
            w = ch.cheapest_window(sl, h, start, start + 36 * 3600)
            if w and (windows[h] is None or w[2] < windows[h]["kr"]):
                windows[h] = {"name": s["name"], "start": ch.hhmm(w[0]), "end": ch.hhmm(w[1]), "kr": round(w[2], 3),
                              "ts": w[0], "tomorrow": datetime.fromtimestamp(w[0], ch.TZ).date() != today}

    def best(key):
        c = [(r[key]["avg"] if key != "current" else r[key]["kr"], r["name"]) for r in rows
             if r[key] and (key == "current" or r[key]["complete"])]
        return None if not c else {"name": min(c)[1], "kr": min(c)[0]}
    return {"name": ch.COMPARE_NAME, "now": now.isoformat(), "chargers": rows,
            "best": {"now": best("current"), "today": best("today"), "tomorrow": best("tomorrow"),
                     "window1": windows[1], "window4": windows[4]}}


@pub.route("/<token>/data")
def public_data(token):
    conn = bp.db()
    s, lst = _resolve(token)
    now = datetime.now(ch.TZ)
    if s is None:
        return _nocache(jsonify(compare_payload(conn, lst, now)))
    today, tomorrow = now.date(), now.date() + timedelta(days=1)
    resp = jsonify(name=s["name"], area=s["area"], thresholds=s["thresholds"], now=now.isoformat(),
                   current=_current(conn, s, now), today=_public_day(conn, s, today), tomorrow=_public_day(conn, s, tomorrow))
    resp.headers["Cache-Control"] = "no-store"
    return resp
