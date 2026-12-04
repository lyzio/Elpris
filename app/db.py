"""Shared SQLite helpers for the retriever and the web app."""
import os
import sqlite3

DB_PATH = os.environ.get("DB_PATH", "/data/elpris.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    area      TEXT    NOT NULL,          -- SE1..SE4
    start_ts  INTEGER NOT NULL,          -- delivery start, unix epoch (UTC)
    end_ts    INTEGER NOT NULL,          -- delivery end,   unix epoch (UTC)
    price     REAL    NOT NULL,          -- currency per MWh
    PRIMARY KEY (area, start_ts)
);
CREATE INDEX IF NOT EXISTS idx_prices_start ON prices (start_ts);

DROP TABLE IF EXISTS wind;                -- replaced by weather (all Open-Meteo, re-fetched automatically)

CREATE TABLE IF NOT EXISTS weather (
    area       TEXT    NOT NULL,         -- SE1..SE4 (one representative point per area)
    ts         INTEGER NOT NULL,         -- hour start, unix epoch (UTC)
    source     TEXT    NOT NULL,         -- 'archive' (reanalysis, past) | 'forecast' (recent + coming days)
    u          REAL,                     -- eastward wind component at 10 m, m/s
    v          REAL,                     -- northward wind component at 10 m, m/s
    gust       REAL,                     -- m/s
    sunshine   REAL,                     -- seconds of sunshine in this hour (0..3600)
    t2m        REAL,                     -- temperature at 2 m, °C
    u100       REAL,                     -- wind components at 100 m (hub height), m/s
    v100       REAL,
    ws100      REAL,                     -- mean wind speed at 100 m across the area's points, m/s
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (area, ts, source)
);
CREATE INDEX IF NOT EXISTS idx_weather_ts ON weather (ts);

CREATE TABLE IF NOT EXISTS sun_daily (
    area       TEXT    NOT NULL,
    day        TEXT    NOT NULL,         -- YYYY-MM-DD, Europe/Stockholm
    source     TEXT    NOT NULL,
    sunrise    INTEGER,                  -- unix epoch, NULL in polar night/day
    sunset     INTEGER,
    daylight   REAL,                     -- seconds between sunrise and sunset
    sunshine   REAL,                     -- seconds of actual sunshine that day
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY (area, day, source)
);

-- ENTSO-E time series, all kinds in one table.
--   kind=price  zone=SE4|DE_LU|PL...  sub=''          value EUR/MWh
--   kind=flow   zone='SE4>DE_LU'      sub=''          value MW (physical flow in that direction)
--   kind=gen    zone=SE1..SE4         sub=B19 (psr)   value MW (actual generation)
--   kind=load   zone=SE1..SE4         sub=''          value MW (actual total load)
--   kind=res    zone=SE|NO            sub=''          value MWh (weekly reservoir filling)
CREATE TABLE IF NOT EXISTS entsoe_series (
    kind  TEXT    NOT NULL,
    zone  TEXT    NOT NULL,
    sub   TEXT    NOT NULL DEFAULT '',
    ts    INTEGER NOT NULL,              -- period start, unix epoch (UTC)
    dur   INTEGER NOT NULL,              -- seconds
    value REAL    NOT NULL,
    PRIMARY KEY (kind, zone, sub, ts)
);
CREATE INDEX IF NOT EXISTS idx_entsoe_ts ON entsoe_series (kind, ts);

-- Unavailability of generation units (ENTSO-E A80), latest revision per document.
CREATE TABLE IF NOT EXISTS outages (
    mrid       TEXT    NOT NULL,         -- document id
    revision   INTEGER NOT NULL,
    zone       TEXT    NOT NULL,
    unit       TEXT    NOT NULL DEFAULT '',  -- e.g. "Ringhals 4"
    psr        TEXT,                     -- B14 = nuclear
    business   TEXT,                     -- A53 planned, A54 forced
    nominal_mw REAL,
    start_ts   INTEGER NOT NULL,
    end_ts     INTEGER NOT NULL,
    avail_mw   REAL    NOT NULL,         -- available capacity during this sub-period
    PRIMARY KEY (mrid, unit, start_ts)
);
CREATE INDEX IF NOT EXISTS idx_outages_time ON outages (start_ts, end_ts);

CREATE TABLE IF NOT EXISTS fx (
    day          TEXT PRIMARY KEY,       -- YYYY-MM-DD (ECB business days only)
    sek_per_eur  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS entsoe_progress (
    dataset     TEXT PRIMARY KEY,        -- e.g. price:SE4, flow:SE4>DE_LU, gen:SE2, outage:SE3
    oldest_day  TEXT,                    -- backfilled down to this day (inclusive)
    recent_at   INTEGER,                 -- last refresh of the recent window
    message     TEXT
);

-- Charging page (/charging): chargers with their own price settings, recipients and rules
CREATE TABLE IF NOT EXISTS chargers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    settings   TEXT    NOT NULL,         -- JSON: name, area, title, vat, fees, thresholds, targets
    position   INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS charge_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    charger_id INTEGER NOT NULL,
    rule       TEXT    NOT NULL,         -- JSON definition
    enabled    INTEGER NOT NULL DEFAULT 1,
    last_key   TEXT,                     -- de-duplication (date for time/published rules)
    last_state INTEGER NOT NULL DEFAULT 0,   -- price rules: was the condition true last check
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS price_forecast (
    area      TEXT    NOT NULL,
    ts        INTEGER NOT NULL,              -- hour start, unix epoch
    p10       REAL    NOT NULL,              -- SEK/MWh, 10 / 50 / 90 % quantiles
    p50       REAL    NOT NULL,
    p90       REAL    NOT NULL,
    issued_at INTEGER NOT NULL,
    PRIMARY KEY (area, ts)
);
-- Every day's forecast as it was issued (one snapshot per zone and day, taken after tomorrow's prices are out),
-- so it can later be compared with the real prices.
CREATE TABLE IF NOT EXISTS forecast_history (
    area       TEXT    NOT NULL,
    issued_day TEXT    NOT NULL,             -- YYYY-MM-DD the forecast was made
    ts         INTEGER NOT NULL,             -- hour it is for
    days_ahead INTEGER NOT NULL,             -- target day - issued day
    p10        REAL    NOT NULL,             -- SEK/MWh
    p50        REAL    NOT NULL,
    p90        REAL    NOT NULL,
    PRIMARY KEY (area, issued_day, ts)
);
CREATE INDEX IF NOT EXISTS idx_fh_ts ON forecast_history (area, ts);

CREATE TABLE IF NOT EXISTS forecast_eval (
    area    TEXT PRIMARY KEY,
    metrics TEXT,                            -- JSON backtest: mae, mae_naive (öre/kWh), band_hit, hours, days
    message TEXT,
    updated INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS charge_settings (    -- settings for "All chargers" (charger id 0)
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL                      -- JSON
);
-- Web push for public charger pages
CREATE TABLE IF NOT EXISTS push_subs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    charger_id INTEGER NOT NULL,
    endpoint   TEXT    NOT NULL,             -- one browser can follow several pages (charger 0 = compare page)
    p256dh     TEXT    NOT NULL,
    auth       TEXT    NOT NULL,
    topics     TEXT    NOT NULL,             -- JSON list: tomorrow, cheap
    created_at INTEGER NOT NULL,
    last_ok    INTEGER,
    fails      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (charger_id, endpoint)
);
CREATE TABLE IF NOT EXISTS push_state (
    charger_id INTEGER NOT NULL,
    key        TEXT    NOT NULL,
    value      TEXT,
    PRIMARY KEY (charger_id, key)
);
CREATE TABLE IF NOT EXISTS charge_sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    charger_id INTEGER NOT NULL,
    start_ts   INTEGER NOT NULL,
    end_ts     INTEGER NOT NULL,
    kwh        REAL    NOT NULL,
    note       TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions ON charge_sessions (charger_id, start_ts);
CREATE TABLE IF NOT EXISTS charge_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL,
    charger_id INTEGER,
    rule_id    INTEGER,
    kind       TEXT    NOT NULL,         -- rule | test | target-test
    ok         INTEGER NOT NULL,
    message    TEXT
);
CREATE TABLE IF NOT EXISTS auth_fail (
    ip TEXT    NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_fail ON auth_fail (ts);

CREATE TABLE IF NOT EXISTS fetch_log (
    delivery_date TEXT    PRIMARY KEY,   -- YYYY-MM-DD (CET delivery day)
    status        TEXT    NOT NULL,      -- final | preliminary | nodata | error
    entries       INTEGER NOT NULL DEFAULT 0,
    fetched_at    INTEGER NOT NULL,      -- unix epoch
    message       TEXT
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")      # web + retriever access concurrently
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection):
    """Bring older databases up to date."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(weather)")}
    for col in ("t2m", "u100", "v100", "ws100"):
        if col not in have:
            conn.execute(f"ALTER TABLE weather ADD COLUMN {col} REAL")
    _migrate_single_charger(conn)
    _migrate_push_unique(conn)
    conn.commit()


def _migrate_push_unique(conn):
    """push_subs used to allow one page per browser (endpoint UNIQUE); now it's one row per page and browser."""
    def done():
        row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='push_subs'").fetchone()
        return not row or "UNIQUE (charger_id, endpoint)" in row[0]
    if done():
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")                       # several processes start at once: only one rebuilds
    try:
        if not done():
            create = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS push_subs"):SCHEMA.index("CREATE TABLE IF NOT EXISTS push_state")]
            conn.execute("ALTER TABLE push_subs RENAME TO push_subs_old")
            conn.execute(create.strip().rstrip(";"))
            conn.execute("""INSERT INTO push_subs (charger_id, endpoint, p256dh, auth, topics, created_at, last_ok, fails)
                            SELECT charger_id, endpoint, p256dh, auth, topics, created_at, last_ok, fails FROM push_subs_old""")
            conn.execute("DROP TABLE push_subs_old")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _migrate_single_charger(conn):
    """Earlier versions had one set of charging settings (ladd_*); turn it into the first charger."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "ladd_settings" not in tables:
        return
    import json
    import time
    if not conn.execute("SELECT 1 FROM chargers LIMIT 1").fetchone():
        settings = {k: json.loads(v) for k, v in conn.execute("SELECT key, value FROM ladd_settings")}
        settings.setdefault("name", "Charger 1")
        cur = conn.execute("INSERT INTO chargers (settings, position, created_at) VALUES (?, 1, ?)",
                           (json.dumps(settings), int(time.time())))
        cid = cur.lastrowid
        if "ladd_rules" in tables:
            conn.execute("""INSERT INTO charge_rules (charger_id, rule, enabled, last_key, last_state, created_at)
                            SELECT ?, rule, enabled, last_key, last_state, created_at FROM ladd_rules""", (cid,))
        if "ladd_log" in tables:
            conn.execute("""INSERT INTO charge_log (ts, charger_id, rule_id, kind, ok, message)
                            SELECT ts, ?, NULL, kind, ok, message FROM ladd_log""", (cid,))
    for t in ("ladd_settings", "ladd_rules", "ladd_log"):
        conn.execute(f"DROP TABLE IF EXISTS {t}")
