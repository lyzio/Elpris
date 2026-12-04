"""
Charging price: total price per charger incl. fees and VAT, statistics and notification rules.

Each charger has its own price area, fees, VAT, colour thresholds, recipients and rules.
Total price for a slot (öre/kWh):
    (spot + fees subject to VAT) * (1 + VAT) + fees added after VAT
"""
import json
from collections import defaultdict
import logging
import os
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Stockholm")
log = logging.getLogger("charging")

DEFAULT_CHARGER = {
    "name": "Charger 1",
    "area": os.environ.get("DEFAULT_AREA", "SE3"),
    "title": "",                                            # notification title; empty = "Elpris <name>"
    "vat": 25.0,                                            # percent
    "fees": [                                               # öre/kWh; add your grid and retailer fees on the page
        {"name": "Energiskatt", "ore": 36.0, "vat": True},
    ],
    "thresholds": {"green": 1.5, "yellow": 2.5, "red": 3.5},   # kr/kWh incl. everything
    "targets": [],                                          # Apprise URLs; empty = APPRISE_URLS from .env
    "pricing": "spot",                                      # spot (per quarter) | daily (day's average spot) | fixed
    "fixed_ore": 0.0,                                       # energy price for "fixed", öre/kWh excl. VAT
    "public_token": "",                                     # non-empty = public page at /p/<token>
}
SETTING_KEYS = tuple(DEFAULT_CHARGER)

PRICING = ("spot", "daily", "fixed")
TRIGGERS = ("time", "published", "price")
METRICS = ("avg", "min", "max", "current", "window", "co2", "forecast")
CONDITIONS = ("always", "below", "above")

DEFAULT_TEMPLATES = {
    "avg": "{emoji} {charger} {day} ({date}): {kr} kr/kWh ({ore} öre/kWh)",
    "min": "{emoji} {charger}: lägsta pris {day} {kr} kr/kWh kl {time}",
    "max": "{emoji} {charger}: högsta pris {day} {kr} kr/kWh kl {time}",
    "current": "{emoji} {charger} just nu: {kr} kr/kWh ({time})",
    "window": "🔌 {charger}: billigaste {hours} h {day} {start}–{end}, snitt {kr} kr/kWh",
    "co2": "🌱 {charger}: {g} g CO₂/kWh ({time})",
    "forecast": "📅 {charger} – laddpris kommande dagar\n{lines}",
}

PRESETS = [
    {"name": "Dagens pris", "trigger": "time", "time": "06:00", "weekdays": [0, 1, 2, 3, 4, 5, 6],
     "day": "today", "metric": "avg", "condition": "always"},
    {"name": "Morgondagens priser", "trigger": "published", "day": "tomorrow", "metric": "avg", "condition": "always"},
    {"name": "Billigt just nu", "trigger": "price", "metric": "current", "condition": "below", "value": 1.5},
    {"name": "Billigaste laddning i natt", "trigger": "time", "time": "20:00", "weekdays": [0, 1, 2, 3, 4, 5, 6],
     "day": "today", "metric": "window", "hours": 4, "until": "07:00", "condition": "always"},
    {"name": "Veckoprognos", "trigger": "time", "time": "18:00", "weekdays": [6], "metric": "forecast", "condition": "always"},
]
PRESETS_ALL = [
    {"name": "Var ska jag ladda i natt?", "trigger": "time", "time": "20:00", "weekdays": [0, 1, 2, 3, 4, 5, 6],
     "day": "today", "metric": "window", "hours": 4, "until": "07:00", "condition": "always"},
    {"name": "Billigast imorgon", "trigger": "published", "day": "tomorrow", "metric": "avg", "condition": "always"},
    {"name": "Veckoprognos alla platser", "trigger": "time", "time": "18:00", "weekdays": [6], "metric": "forecast",
     "condition": "always"},
]
ALL_TEMPLATES = {
    "window": "🔌 Ladda hos {best}: {start}–{end}, snitt {kr} kr/kWh\n{lines}",
    "avg": "{emoji} Billigast {day}: {best}, {kr} kr/kWh i snitt\n{lines}",
    "min": "{emoji} Lägsta pris {day}: {best} kl {time}, {kr} kr/kWh\n{lines}",
    "max": "{emoji} Högsta pris {day}: {best} kl {time}, {kr} kr/kWh\n{lines}",
    "current": "{emoji} Billigast just nu: {best}, {kr} kr/kWh\n{lines}",
    "co2": "🌱 Renast just nu: {best}, {g} g CO₂/kWh\n{lines}",
    "forecast": "📅 Var är det billigast att ladda kommande dagar?\n{lines}",
}
WEEKDAYS_SV = ["mån", "tis", "ons", "tor", "fre", "lör", "sön"]


# ---------------- chargers ----------------

def env_targets():
    return os.environ.get("APPRISE_URLS", "").replace(",", " ").split()


def _merge(raw: dict) -> dict:
    s = json.loads(json.dumps(DEFAULT_CHARGER))
    s.update({k: v for k, v in raw.items() if k in SETTING_KEYS})
    return s


def chargers(conn):
    """All chargers as {id: settings}, in creation order."""
    return {cid: {"id": cid, **_merge(json.loads(raw))}
            for cid, raw in conn.execute("SELECT id, settings FROM chargers ORDER BY position, id")}


ALL_ID = 0                                                  # pseudo charger: rules that compare every charger
ALL_NAME = "Alla laddplatser"


def _settings(conn):
    return {k: json.loads(v) for k, v in conn.execute("SELECT key, value FROM charge_settings")}


def get_all(conn):
    vals = _settings(conn)
    return {"id": ALL_ID, "all": True, "name": ALL_NAME, "title": vals.get("title", ""), "targets": vals.get("targets", []),
            "compare_ids": vals.get("compare_ids", []), "compare_token": vals.get("compare_token", "")}


# ---- public compare page: one link that shows the chosen chargers side by side ----
COMPARE_NAME = "Jämför laddplatser"


def set_compare(conn, ids=None, enabled=None, regenerate=False):
    """Choose which chargers the compare page shows and turn its link on/off. Returns (ids, token)."""
    import secrets
    vals = _settings(conn)
    cur_ids, token = vals.get("compare_ids", []), vals.get("compare_token", "")
    if ids is not None:
        known = chargers(conn)
        cur_ids = [i for i in dict.fromkeys(int(x) for x in ids) if i in known]
    if enabled is False:
        token = ""
    elif enabled and (regenerate or not token):
        token = secrets.token_urlsafe(12)
    with conn:
        conn.execute("INSERT OR REPLACE INTO charge_settings (key, value) VALUES ('compare_ids', ?)", (json.dumps(cur_ids),))
        conn.execute("INSERT OR REPLACE INTO charge_settings (key, value) VALUES ('compare_token', ?)", (json.dumps(token),))
    return cur_ids, token


def compare_chargers(conn):
    """The chargers on the compare page, in tab order (deleted ones drop out)."""
    ids = set(_settings(conn).get("compare_ids", []))
    return [s for s in chargers(conn).values() if s["id"] in ids]


def compare_by_token(conn, token: str):
    if not token or len(token) < 12:
        return None
    import hmac
    t = _settings(conn).get("compare_token", "")
    return compare_chargers(conn) if t and hmac.compare_digest(t, token) else None


def update_all(conn, new: dict):
    s = get_all(conn)
    if "title" in new:
        s["title"] = str(new["title"]).strip()[:80]
    if "targets" in new:
        s["targets"] = [u.strip() for u in new["targets"] if isinstance(u, str) and u.strip()][:10]
    with conn:
        for k in ("title", "targets"):
            conn.execute("INSERT OR REPLACE INTO charge_settings (key, value) VALUES (?, ?)", (k, json.dumps(s[k])))
    return s


def get_charger(conn, cid: int):
    if cid == ALL_ID:
        return get_all(conn)
    row = conn.execute("SELECT settings FROM chargers WHERE id=?", (cid,)).fetchone()
    if not row:
        raise LookupError("unknown charger")
    return {"id": cid, **_merge(json.loads(row[0]))}


def targets(s: dict):
    return s["targets"] or env_targets()


def title(s: dict):
    return s["title"] or f"Elpris {s['name']}"


def ensure_charger(conn):
    """Make sure at least one charger exists; returns the first id."""
    row = conn.execute("SELECT id FROM chargers ORDER BY position, id LIMIT 1").fetchone()
    if row:
        return row[0]
    return create_charger(conn, {})


def create_charger(conn, settings: dict, areas=None):
    s = _clean(_merge(settings), settings, areas)
    s["public_token"] = ""                                  # a copied charger never inherits the public link
    with conn:
        pos = conn.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM chargers").fetchone()[0]
        cur = conn.execute("INSERT INTO chargers (settings, position, created_at) VALUES (?, ?, ?)",
                           (json.dumps(s), pos, int(time.time())))
    return cur.lastrowid


def update_charger(conn, cid: int, new: dict, areas):
    if cid == ALL_ID:
        return update_all(conn, new)
    s = _clean(get_charger(conn, cid), new, areas)
    with conn:
        conn.execute("UPDATE chargers SET settings=? WHERE id=?", (json.dumps({k: s[k] for k in SETTING_KEYS}), cid))
    return {"id": cid, **s}


def set_public(conn, cid: int, enabled: bool, regenerate: bool = False):
    """Turn the public page on/off; regenerate gives it a new link (the old one stops working)."""
    import secrets
    s = get_charger(conn, cid)
    if s.get("all"):
        raise ValueError("'All chargers' has no public page")
    token = s.get("public_token") or ""
    if not enabled:
        token = ""
    elif regenerate or not token:
        token = secrets.token_urlsafe(12)
    s["public_token"] = token
    with conn:
        conn.execute("UPDATE chargers SET settings=? WHERE id=?", (json.dumps({k: s[k] for k in SETTING_KEYS}), cid))
    return token


def charger_by_token(conn, token: str):
    if not token or len(token) < 12:
        return None
    import hmac
    for s in chargers(conn).values():
        if s.get("public_token") and hmac.compare_digest(s["public_token"], token):
            return s
    return None


def delete_charger(conn, cid: int):
    if cid == ALL_ID:
        raise ValueError("'All chargers' can't be deleted")
    if conn.execute("SELECT COUNT(*) FROM chargers").fetchone()[0] <= 1:
        raise ValueError("can't delete the last charger")
    with conn:
        conn.execute("DELETE FROM charge_rules WHERE charger_id=?", (cid,))
        conn.execute("DELETE FROM charge_sessions WHERE charger_id=?", (cid,))
        conn.execute("DELETE FROM chargers WHERE id=?", (cid,))


def _clean(s: dict, new: dict, areas) -> dict:
    s = {k: s[k] for k in SETTING_KEYS}
    if "name" in new:
        s["name"] = str(new["name"]).strip()[:40] or s["name"]
    if "area" in new:
        if areas is not None and new["area"] not in areas:
            raise ValueError("unknown area")
        s["area"] = str(new["area"])
    if "title" in new:
        s["title"] = str(new["title"]).strip()[:80]
    if "vat" in new:
        s["vat"] = _num(new["vat"], 0, 100)
    if "fees" in new:
        fees = []
        for f in list(new["fees"])[:30]:
            name = str(f.get("name", "")).strip()[:60]
            if name:
                fees.append({"name": name, "ore": _num(f.get("ore", 0) or 0, -1000, 10000), "vat": bool(f.get("vat"))})
        s["fees"] = fees
    if "thresholds" in new:
        t = new["thresholds"]
        s["thresholds"] = {k: _num(t.get(k), -100, 100) for k in ("green", "yellow", "red")}
    if "targets" in new:
        s["targets"] = [u.strip() for u in new["targets"] if isinstance(u, str) and u.strip()][:10]
    if "pricing" in new:
        if new["pricing"] not in PRICING:
            raise ValueError("pricing must be spot, daily or fixed")
        s["pricing"] = new["pricing"]
    if "fixed_ore" in new:
        s["fixed_ore"] = _num(new["fixed_ore"] or 0, -1000, 10000)
    return s


def _num(v, lo, hi):
    v = float(str(v).replace(",", "."))
    if not (lo <= v <= hi):
        raise ValueError(f"value {v} out of range")
    return v


# ---------------- prices ----------------

def total_ore(spot_ore: float, s: dict) -> float:
    with_vat = sum(f["ore"] for f in s["fees"] if f["vat"])
    after = sum(f["ore"] for f in s["fees"] if not f["vat"])
    return (spot_ore + with_vat) * (1 + s["vat"] / 100) + after


def emoji(kr: float, s: dict) -> str:
    t = s["thresholds"]
    if kr > t["red"]:
        return "🔴"
    if kr > t["yellow"]:
        return "🟡"
    if kr < t["green"]:
        return "🟢"
    return "⚪"


def level(kr: float, s: dict) -> str:
    return {"🔴": "red", "🟡": "yellow", "🟢": "green", "⚪": "white"}[emoji(kr, s)]


def midnight(d: date) -> datetime:
    return datetime.combine(d, dtime.min, tzinfo=TZ)


def slots(conn, s, start: datetime, end: datetime):
    """[(start_ts, end_ts, energy_ore, total_kr)] ordered.

    energy_ore is what the charger pays for the energy itself: the slot's spot price, the day's average spot
    price, or the fixed price, depending on the charger's price model.
    """
    rows = conn.execute(
        "SELECT start_ts, end_ts, price FROM prices WHERE area=? AND start_ts >= ? AND start_ts < ? ORDER BY start_ts",
        (s["area"], int(start.timestamp()), int(end.timestamp())),
    ).fetchall()
    model = s.get("pricing", "spot")
    if model == "daily" and rows:
        days = day_spot_averages(conn, s["area"], datetime.fromtimestamp(rows[0][0], TZ).date(),
                                 datetime.fromtimestamp(rows[-1][0], TZ).date())
    out = []
    for st, en, price in rows:
        if model == "fixed":
            spot = s.get("fixed_ore", 0.0)
        elif model == "daily":
            spot = days.get(datetime.fromtimestamp(st, TZ).date(), price / 10)
        else:
            spot = price / 10
        out.append((st, en, spot, total_ore(spot, s) / 100))
    return out


def day_spot_averages(conn, area, first: date, last: date):
    """{date: time-weighted average spot öre/kWh} for whole local days."""
    acc = defaultdict(lambda: [0.0, 0])
    for st, en, price in conn.execute(
        "SELECT start_ts, end_ts, price FROM prices WHERE area=? AND start_ts >= ? AND start_ts < ?",
        (area, int(midnight(first).timestamp()), int(midnight(last + timedelta(days=1)).timestamp())),
    ):
        a = acc[datetime.fromtimestamp(st, TZ).date()]
        a[0] += price / 10 * (en - st)
        a[1] += en - st
    return {d: v[0] / v[1] for d, v in acc.items() if v[1]}


def energy_from_spot(spot_ore: float, s: dict) -> float:
    """Energy price for a (forecast) spot price under the charger's price model. Daily = averaged later by the caller."""
    return s.get("fixed_ore", 0.0) if s.get("pricing") == "fixed" else spot_ore


def day_slots(conn, s, d: date):
    return slots(conn, s, midnight(d), midnight(d + timedelta(days=1)))


def covers_day(sl, d: date) -> bool:
    need = (midnight(d + timedelta(days=1)) - midnight(d)).total_seconds()
    return sum(en - st for st, en, *_ in sl) >= need - 3600     # allow one missing hour


def avg(sl):
    dur = sum(en - st for st, en, *_ in sl)
    return sum((en - st) * kr for st, en, _s, kr in sl) / dur if dur else None


def hhmm(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def cheapest_window(sl, hours: float, start_ts: int, end_ts: int):
    """Cheapest contiguous window of `hours` within [start_ts, end_ts). Returns (start, end, avg_kr) or None."""
    need = int(hours * 3600)
    sl = [x for x in sl if x[0] >= start_ts and x[1] <= end_ts]
    best = None
    for i in range(len(sl)):
        dur, cost, j = 0, 0.0, i
        while j < len(sl) and dur < need:
            if j > i and sl[j][0] != sl[j - 1][1]:
                break                                       # gap in data
            take = min(sl[j][1] - sl[j][0], need - dur)
            dur += take
            cost += take * sl[j][3]
            j += 1
        if dur == need:
            a = cost / need
            if best is None or a < best[2]:
                best = (sl[i][0], sl[i][0] + need, a)
    return best


# ---------------- rules ----------------

def clean_rule(r: dict) -> dict:
    trigger = r.get("trigger", "time")
    if trigger not in TRIGGERS:
        raise ValueError("unknown trigger")
    metric = r.get("metric", "avg")
    if metric not in METRICS:
        raise ValueError("unknown metric")
    condition = r.get("condition", "always")
    if condition not in CONDITIONS:
        raise ValueError("unknown condition")
    out = {
        "name": str(r.get("name") or "Rule").strip()[:80],
        "trigger": trigger,
        "metric": (metric if metric in ("current", "co2") else "current") if trigger == "price" else metric,
        "condition": condition,
        "template": str(r.get("template") or "").strip()[:500],
    }
    if trigger == "time":
        out["time"] = _hhmm(r.get("time", "07:00"))
        days = [int(d) for d in r.get("weekdays", list(range(7))) if str(d).isdigit() and 0 <= int(d) <= 6]
        out["weekdays"] = sorted(set(days)) or list(range(7))
        out["day"] = "tomorrow" if r.get("day") == "tomorrow" else "today"
    elif trigger == "published":
        out["day"] = "tomorrow"
    else:
        out["day"] = "today"
    if out["metric"] in ("current", "co2") and out["day"] == "tomorrow":
        out["day"] = "today"
    if out["metric"] == "window":
        out["hours"] = _num(r.get("hours", 3), 0.25, 24)
        out["until"] = _hhmm(r.get("until", "07:00"))
    if condition != "always":
        out["value"] = _num(r.get("value", 0), 0, 3000) if out["metric"] == "co2" else _num(r.get("value", 0), -100, 100)
    return out


def _hhmm(v):
    t = datetime.strptime(str(v).strip(), "%H:%M")
    return t.strftime("%H:%M")


def describe(r: dict) -> str:
    """Short English summary of a rule for the settings page."""
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    if r["trigger"] == "time":
        wd = r.get("weekdays", [])
        when = f"{'Every day' if len(wd) == 7 else ', '.join(names[d] for d in wd)} at {r['time']}"
    elif r["trigger"] == "published":
        when = "When tomorrow's prices are published"
    else:
        when = "When CO₂ right now" if r["metric"] == "co2" else "When the current price"
    hours = f"{r.get('hours', 0):g}"
    what = {"avg": "day average", "min": "lowest price", "max": "highest price", "current": "price right now",
            "window": f"cheapest {hours} h before {r.get('until')}", "co2": "CO₂ right now",
            "forecast": "price for the coming days (forecast)"}[r["metric"]]
    unit = "g" if r["metric"] == "co2" else "kr"
    val = (lambda v: f"{v:g}") if r["metric"] == "co2" else fmt
    if r["trigger"] == "price":
        side = "drops below" if r["condition"] == "below" else "rises above" if r["condition"] == "above" else "changes"
        lim = f" {val(r['value'])} {unit}" if r["condition"] != "always" else ""
        return f"{when} {side}{lim}"
    if r["metric"] in ("current", "co2", "forecast") or (r["metric"] == "window" and r["day"] == "today"):
        day = ""
    else:
        day = " tomorrow" if r["day"] == "tomorrow" else " today"
    cond = "" if r["condition"] == "always" else f", only if {'below' if r['condition'] == 'below' else 'above'} {val(r['value'])} {unit}"
    if r["metric"] == "forecast" and cond:
        cond = cond.replace("only if", "only if the cheapest day is")
    return f"{when}: {what}{day}{cond}"


def fmt(v, d=2):
    return f"{v:.{d}f}".replace(".", ",").replace("-", "−")


def evaluate(conn, s, r: dict, now: datetime | None = None):
    if s.get("all"):
        return evaluate_all(conn, r, now)
    return _evaluate(conn, s, r, now)


def evaluate_all(conn, r: dict, now: datetime | None = None):
    """Run the rule for every charger and say where (and when) it's best. Best = lowest value."""
    now = now or datetime.now(TZ)
    cs = list(chargers(conn).values())
    if not cs:
        return {"available": False, "text": "Inga laddplatser."}
    if r["metric"] == "forecast":
        per = {c["id"]: {d: (kr, real) for d, kr, real in coming_days(conn, c, now.date())} for c in cs}
        dates = sorted({d for v in per.values() for d in v})
        if not dates:
            return {"available": False, "text": "Ingen prognos ännu."}
        lines, best_vals = [], []
        for d in dates:
            opts = sorted(((per[c["id"]][d][0], per[c["id"]][d][1], c) for c in cs if d in per[c["id"]]), key=lambda x: x[0])
            kr, real, c = opts[0]
            best_vals.append(kr)
            others = ", ".join(f"{o[2]['name']} {'' if o[1] else '≈'}{fmt(o[0])}" for o in opts[1:])
            lines.append(f"{emoji(kr, c)} {WEEKDAYS_SV[d.weekday()]} {d.day}/{d.month} {c['name']} {'' if real else '≈'}{fmt(kr)} kr"
                         + (f" ({others})" if others else ""))
        if any(not real for v in per.values() for _k, real in v.values()):
            lines.append("≈ = prognos")
        value = min(best_vals)
        vars_ = {"lines": "\n".join(lines), "best": "", "kr": fmt(value)}
    else:
        results = []
        for c in cs:
            res = _evaluate(conn, c, {**r, "template": "", "condition": "always"}, now)
            if res["available"]:
                results.append((res["value"], c, res))
        if not results:
            first = _evaluate(conn, cs[0], {**r, "template": "", "condition": "always"}, now)
            return {"available": False, "text": first["text"]}
        results.sort(key=lambda x: x[0])
        value, best, bres = results[0]
        v = bres["vars"]
        lines = []
        for i, (val, c, res) in enumerate(results, 1):
            w = res["vars"]
            if r["metric"] == "window":
                lines.append(f"{i}. {c['name']} {w['start']}–{w['end']} {w['kr']} kr")
            elif r["metric"] == "co2":
                lines.append(f"{i}. {c['name']} {w['g']} g ({c['area']})")
            else:
                at = f" kl {w['time']}" if r["metric"] in ("min", "max") else ""
                lines.append(f"{i}. {w['emoji']} {c['name']}{at} {w['kr']} kr")
        vars_ = {**v, "best": best["name"], "lines": "\n".join(lines)}
    met = (r["condition"] == "always" or (r["condition"] == "below" and value < r["value"])
           or (r["condition"] == "above" and value > r["value"]))
    vars_.setdefault("emoji", "")
    vars_.setdefault("g", "")
    for k in ("start", "end", "time", "day", "date", "hours", "area", "ore", "cheapest_day"):
        vars_.setdefault(k, "")
    vars_["charger"] = ALL_NAME
    template = r.get("template") or ALL_TEMPLATES[r["metric"]]
    try:
        text = template.format(**vars_)
    except (KeyError, IndexError, ValueError) as exc:
        text = f"(fel i mallen: {exc}) " + ALL_TEMPLATES[r["metric"]].format(**vars_)
    return {"available": True, "value": round(value, 4), "met": met, "text": text, "vars": vars_}


def _evaluate(conn, s, r: dict, now: datetime | None = None):
    """Compute a rule's value and message now. Returns dict(available, value, met, text, detail)."""
    now = now or datetime.now(TZ)
    today = now.date()
    d = today + timedelta(days=1) if r["day"] == "tomorrow" else today
    day_word = "imorgon" if d != today else "idag"
    vars_ = {"area": s["area"], "charger": s["name"], "date": d.isoformat(), "day": day_word,
             "hours": "", "start": "", "end": "", "time": ""}

    if r["metric"] == "forecast":
        days = coming_days(conn, s, today)
        if not days:
            return {"available": False, "text": "Ingen prognos ännu."}
        cheapest = min(days, key=lambda x: x[1])
        lines = []
        for d_, kr, real in days:
            mark = "  ← billigast" if d_ == cheapest[0] else ""
            lines.append(f"{emoji(kr, s)} {WEEKDAYS_SV[d_.weekday()]} {d_.day}/{d_.month} {'' if real else '≈'}{fmt(kr)} kr{mark}")
        if any(not real for _d, _k, real in days):
            lines.append("≈ = prognos")
        value = cheapest[1]
        vars_.update(lines="\n".join(lines), cheapest_day=f"{WEEKDAYS_SV[cheapest[0].weekday()]} {cheapest[0].day}/{cheapest[0].month}",
                     day="", date=days[0][0].isoformat())
    elif r["metric"] == "co2":
        import mix
        latest = mix.latest_consumption(conn, s["area"], int(now.timestamp()))
        if not latest:
            return {"available": False, "text": "Ingen CO₂-data för de senaste timmarna."}
        value, vars_["time"] = latest[1], f"{hhmm(latest[0])}–{hhmm(latest[0] + 3600)}"
    elif r["metric"] == "current":
        sl = slots(conn, s, now - timedelta(hours=2), now + timedelta(hours=1))
        cur = next((x for x in sl if x[0] <= now.timestamp() < x[1]), None)
        if not cur:
            return {"available": False, "text": "Inget pris för just nu."}
        value, vars_["time"] = cur[3], f"{hhmm(cur[0])}–{hhmm(cur[1])}"
    elif r["metric"] == "window":
        until = datetime.strptime(r["until"], "%H:%M").time()
        if r["day"] == "tomorrow" or r["trigger"] == "published":
            frm = midnight(d)
            to = datetime.combine(d, until, tzinfo=TZ)
            if to <= frm:
                to = midnight(d + timedelta(days=1))
        else:
            frm = now
            to = datetime.combine(today, until, tzinfo=TZ)
            if to <= now:
                to += timedelta(days=1)
        sl = slots(conn, s, frm - timedelta(hours=1), to)
        w = cheapest_window(sl, r["hours"], int(frm.timestamp()) - int(frm.timestamp()) % 900, int(to.timestamp()))
        if not w:
            return {"available": False, "text": f"Inga priser för hela perioden fram till {to.strftime('%a %H:%M')} ännu."}
        value = w[2]
        vars_.update(start=hhmm(w[0]), end=hhmm(w[1]), hours=fmt(r["hours"], 2).rstrip("0").rstrip(","))
        if datetime.fromtimestamp(w[0], TZ).date() != today:
            vars_["day"] = "imorgon"
    else:
        sl = day_slots(conn, s, d)
        if not sl or not covers_day(sl, d):
            return {"available": False, "text": f"Priserna för {d.isoformat()} är inte publicerade ännu."}
        if r["metric"] == "avg":
            value = avg(sl)
        else:
            pick = min(sl, key=lambda x: x[3]) if r["metric"] == "min" else max(sl, key=lambda x: x[3])
            value, vars_["time"] = pick[3], hhmm(pick[0])

    met = (r["condition"] == "always" or (r["condition"] == "below" and value < r["value"])
           or (r["condition"] == "above" and value > r["value"]))
    vars_.setdefault("lines", "")
    vars_.setdefault("cheapest_day", "")
    if r["metric"] == "co2":
        vars_.update(g=f"{value:.0f}", kr="", ore="", emoji="🌱")
    else:
        vars_.update(kr=fmt(value), ore=fmt(value * 100), emoji=emoji(value, s), g="")
    template = r.get("template") or DEFAULT_TEMPLATES[r["metric"]]
    try:
        text = template.format(**vars_)
    except (KeyError, IndexError, ValueError) as exc:
        text = f"(fel i mallen: {exc}) " + DEFAULT_TEMPLATES[r["metric"]].format(**vars_)
    return {"available": True, "value": round(value, 4), "met": met, "text": text, "vars": vars_}


def coming_days(conn, s, today, n=7):
    """[(date, avg total kr, is_real)] for up to n days from tomorrow: real prices where published, else the forecast."""
    out = []
    fc_rows = conn.execute("SELECT ts, p50 FROM price_forecast WHERE area=? AND ts >= ?",
                           (s["area"], int(midnight(today + timedelta(days=1)).timestamp()))).fetchall()
    fc = defaultdict(list)
    for ts, p in fc_rows:
        fc[datetime.fromtimestamp(ts, TZ).date()].append(total_ore(energy_from_spot(p / 10, s), s) / 100)
    for i in range(1, n + 1):
        d = today + timedelta(days=i)
        sl = day_slots(conn, s, d)
        if sl and covers_day(sl, d):
            out.append((d, avg(sl), True))
        elif len(fc.get(d, [])) >= 20:
            out.append((d, sum(fc[d]) / len(fc[d]), False))
    return out


# ---------------- sending ----------------

def send(targets, title, body):
    """Send through Apprise. Returns (ok, detail)."""
    if not targets:
        return False, "No recipients (Apprise URLs) set."
    try:
        import apprise
    except ImportError:
        return False, "Apprise is not installed."
    ap = apprise.Apprise()
    bad = [u for u in targets if not ap.add(u)]
    if not len(ap):
        return False, "Invalid Apprise URL: " + ", ".join(_mask(u) for u in bad)
    with apprise.LogCapture(level=logging.WARNING) as logs:
        ok = ap.notify(title=title, body=body)
        detail = logs.getvalue().strip()
    if bad:
        detail = ("Invalid URL: " + ", ".join(_mask(u) for u in bad) + ". " + detail).strip()
    return bool(ok), (detail[-500:] if detail else ("Sent" if ok else "Failed"))


def _mask(u: str) -> str:
    return u[:18] + "…" if len(u) > 20 else u


def log_send(conn, kind, charger_id, rule_id, ok, message):
    with conn:
        conn.execute("INSERT INTO charge_log (ts, charger_id, rule_id, kind, ok, message) VALUES (?,?,?,?,?,?)",
                     (int(time.time()), charger_id, rule_id, kind, int(ok), message[:1000]))
        conn.execute("DELETE FROM charge_log WHERE id NOT IN (SELECT id FROM charge_log ORDER BY id DESC LIMIT 1000)")


def rules(conn, charger_id=None, enabled_only=False):
    q, args = "SELECT id, charger_id, rule, enabled, last_key, last_state FROM charge_rules WHERE 1=1", []
    if charger_id is not None:
        q += " AND charger_id=?"
        args.append(charger_id)
    if enabled_only:
        q += " AND enabled=1"
    return [{"id": i, "charger_id": c, **json.loads(r), "enabled": bool(e), "last_key": k, "last_state": bool(st)}
            for i, c, r, e, k, st in conn.execute(q + " ORDER BY id", args)]


# ---------------- scheduler (used by notify.py) ----------------

def tick(conn, now: datetime | None = None):
    """Check every enabled rule once. Returns list of (rule_id, sent, text)."""
    now = now or datetime.now(TZ)
    all_chargers = chargers(conn)
    today = now.date()
    done = []
    all_chargers[ALL_ID] = get_all(conn)
    for r in rules(conn, enabled_only=True):
        s = all_chargers.get(r["charger_id"])
        if s is None:
            continue
        try:
            if r["trigger"] == "time":
                due = datetime.combine(today, datetime.strptime(r["time"], "%H:%M").time(), tzinfo=TZ)
                if today.weekday() not in r["weekdays"] or now < due or r["last_key"] == today.isoformat():
                    continue
                key = today.isoformat()
                if now - due > timedelta(hours=2):                  # e.g. server was down: skip, don't spam late
                    _set(conn, r["id"], last_key=key)
                    continue
                res = evaluate(conn, s, r, now)
                if not res["available"]:
                    if now - due > timedelta(minutes=90):
                        _set(conn, r["id"], last_key=key)
                        log_send(conn, "rule", s["id"], r["id"], False, f"{r['name']}: {res['text']}")
                    continue                                        # keep trying for a while
                _set(conn, r["id"], last_key=key)
                if res["met"]:
                    done.append(_deliver(conn, s, r, res))
            elif r["trigger"] == "published":
                tomorrow = today + timedelta(days=1)
                if r["last_key"] == tomorrow.isoformat():
                    continue
                areas = [c for c in all_chargers.values() if not c.get("all")] if s.get("all") else [s]
                if not areas or not all(covers_day(day_slots(conn, c, tomorrow), tomorrow) for c in areas):
                    continue
                res = evaluate(conn, s, r, now)
                _set(conn, r["id"], last_key=tomorrow.isoformat())
                if res["available"] and res["met"]:
                    done.append(_deliver(conn, s, r, res))
            else:                                                   # price: send when the condition becomes true
                res = evaluate(conn, s, r, now)
                if not res["available"]:
                    continue
                if res["met"] and not r["last_state"]:
                    done.append(_deliver(conn, s, r, res))
                if res["met"] != r["last_state"]:
                    _set(conn, r["id"], last_state=int(res["met"]))
        except Exception as exc:                                    # noqa: BLE001 - one bad rule must not stop the rest
            log.exception("rule %s failed", r.get("id"))
            log_send(conn, "rule", s["id"], r.get("id"), False, f"{r.get('name')}: error {exc}")
    return done


def _set(conn, rid, **kw):
    with conn:
        for col, val in kw.items():
            conn.execute(f"UPDATE charge_rules SET {col}=? WHERE id=?", (val, rid))


def _deliver(conn, s, r, res):
    ok, detail = send(targets(s), title(s), res["text"])
    log_send(conn, "rule", s["id"], r["id"], ok, f"{r['name']}: {res['text']}" + ("" if ok else f" — {detail}"))
    return (r["id"], ok, res["text"])


# ---------------- charging log ----------------

def add_session(conn, cid: int, start: datetime, end: datetime, kwh, note=""):
    if end <= start:
        raise ValueError("end must be after start")
    if end - start > timedelta(days=3):
        raise ValueError("a session can be at most 3 days")
    kwh = _num(kwh, 0.01, 1000)
    with conn:
        cur = conn.execute(
            "INSERT INTO charge_sessions (charger_id, start_ts, end_ts, kwh, note, created_at) VALUES (?,?,?,?,?,?)",
            (cid, int(start.timestamp()), int(end.timestamp()), kwh, str(note or "").strip()[:200], int(time.time())))
    return cur.lastrowid


COMPARE_WITH = {"spot": "daily", "daily": "spot", "fixed": "daily"}   # what "Saved" is measured against


def _r2(v):
    return None if v is None else round(v, 2) + 0.0                  # + 0.0 turns -0.0 into 0.0


def session_cost(conn, s, start_ts, end_ts, kwh, intensities=None):
    """Spread kWh evenly over the session and price each part under the charger's price model.

    "Saved" compares with the same session under another model, same fees and VAT:
      spot (per quarter) -> the day's average spot price
      daily average      -> per-quarter spot prices
      fixed              -> the day's average spot price
    Returns dict(cost, avg, compare, compare_cost, compare_avg, saving, coverage, co2_kg). Uses current fees.
    """
    dur = end_ts - start_ts
    spot_s = {**s, "pricing": "spot"}
    sl = slots(conn, spot_s, datetime.fromtimestamp(start_ts - 3600, TZ), datetime.fromtimestamp(end_ts, TZ))
    days = day_spot_averages(conn, s["area"], datetime.fromtimestamp(start_ts, TZ).date(), datetime.fromtimestamp(end_ts, TZ).date())

    def energy(model, st, spot):
        if model == "fixed":
            return s.get("fixed_ore", 0.0)
        if model == "daily":
            return days.get(datetime.fromtimestamp(st, TZ).date(), spot)
        return spot

    model = s.get("pricing", "spot")
    other = COMPARE_WITH[model]
    cost = alt = covered = 0.0
    for st, en, spot, _kr in sl:
        ov = min(en, end_ts) - max(st, start_ts)
        if ov > 0:
            share = kwh * ov / dur
            cost += share * total_ore(energy(model, st, spot), s) / 100
            alt += share * total_ore(energy(other, st, spot), s) / 100
            covered += ov
    coverage = covered / dur if dur else 0
    out = {"coverage": round(coverage, 3), "cost": None, "avg": None, "compare": other, "compare_cost": None,
           "compare_avg": None, "saving": None, "co2_kg": None}
    if coverage >= 0.95:
        cost, alt = cost / coverage, alt / coverage            # tiny gaps: scale up instead of under-counting
        out.update(cost=_r2(cost), avg=round(cost / kwh, 3), compare_cost=_r2(alt), compare_avg=round(alt / kwh, 3),
                   saving=_r2(alt - cost))
    if intensities:
        g = n = 0.0
        h = start_ts - start_ts % 3600
        while h < end_ts:
            ov = min(h + 3600, end_ts) - max(h, start_ts)
            iv = intensities.get(h)
            if iv is not None and ov > 0:
                g += iv * ov
                n += ov
            h += 3600
        if n >= 0.8 * dur:
            out["co2_kg"] = round(g / n * kwh / 1000, 2)
    return out


def sessions(conn, cid: int, since_ts=0):
    import mix
    s = get_charger(conn, cid)
    rows = conn.execute(
        "SELECT id, start_ts, end_ts, kwh, note FROM charge_sessions WHERE charger_id=? AND start_ts >= ? ORDER BY start_ts DESC",
        (cid, since_ts)).fetchall()
    inten = {}
    if rows:
        lo, hi = min(r[1] for r in rows), max(r[2] for r in rows)
        res = mix.intensity(conn, [s["area"]], lo - lo % 3600, hi + 3600).get(s["area"], {})
        inten = {h: v["consumption"] for h, v in res.items() if v["consumption"] is not None}
    out = []
    for sid, st, en, kwh, note in rows:
        out.append({"id": sid, "start": st, "end": en, "kwh": kwh, "note": note or "",
                    **session_cost(conn, s, st, en, kwh, inten)})
    months = {}
    for x in out:
        m = datetime.fromtimestamp(x["start"], TZ).strftime("%Y-%m")
        b = months.setdefault(m, {"month": m, "sessions": 0, "kwh": 0.0, "cost": 0.0, "saving": 0.0, "co2_kg": 0.0, "priced_kwh": 0.0})
        b["sessions"] += 1
        b["kwh"] += x["kwh"]
        if x["cost"] is not None:
            b["cost"] += x["cost"]
            b["priced_kwh"] += x["kwh"]
            b["saving"] += x["saving"] or 0
        b["co2_kg"] += x["co2_kg"] or 0
    for b in months.values():
        b["avg"] = round(b["cost"] / b["priced_kwh"], 3) if b["priced_kwh"] else None
        for k in ("kwh", "cost", "saving", "co2_kg"):
            b[k] = round(b[k], 2)
    return out, sorted(months.values(), key=lambda b: b["month"], reverse=True)
