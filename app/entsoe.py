"""
ENTSO-E Transparency Platform client and XML parsers.

API: https://web-api.tp.entsoe.eu/api?securityToken=...  (token in ENTSOE_TOKEN)
Responses are XML; unavailability (A80) comes as a ZIP of XML documents.
"""
import csv
import io
import os
import re
import zipfile
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import requests

from version import USER_AGENT

API_URL = os.environ.get("ENTSOE_URL", "https://web-api.tp.entsoe.eu/api")
ECB_URL = "https://data-api.ecb.europa.eu/service/data/EXR/D.SEK.EUR.SP00.A"
UA = {"User-Agent": USER_AGENT}

# EIC codes
ZONES = {
    "SE1": "10Y1001A1001A44P",
    "SE2": "10Y1001A1001A45N",
    "SE3": "10Y1001A1001A46L",
    "SE4": "10Y1001A1001A47J",
    "DE_LU": "10Y1001A1001A82H",
    "PL": "10YPL-AREA-----S",
    "LT": "10YLT-1001A0008Q",
    "DK1": "10YDK-1--------W",
    "DK2": "10YDK-2--------M",
    "FI": "10YFI-1--------U",
    "NO1": "10YNO-1--------2",
    "NO2": "10YNO-2--------T",
    "NO3": "10YNO-3--------J",
    "NO4": "10YNO-4--------9",
    "NO5": "10Y1001A1001A48H",
    "EE": "10Y1001A1001A39I",
    "LV": "10YLV-1001A00074",
}
COUNTRIES = {"SE": "10YSE-1--------K", "NO": "10YNO-0--------C"}

PSR = {
    "B01": "Biomass", "B02": "Lignite", "B04": "Fossil gas", "B05": "Hard coal", "B06": "Oil",
    "B09": "Geothermal", "B10": "Hydro pumped storage", "B11": "Hydro run-of-river", "B12": "Hydro reservoir",
    "B14": "Nuclear", "B15": "Other renewable", "B16": "Solar", "B17": "Waste", "B18": "Wind offshore",
    "B19": "Wind onshore", "B20": "Other",
}


class EntsoeError(Exception):
    def __init__(self, msg, retry=False):
        super().__init__(msg)
        self.retry = retry


def fmt_period(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%d%H%M")


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el, *path):
    for name in path:
        if el is None:
            return None
        el = _child(el, name)
    return None if el is None else (el.text or "").strip()


def _iso(s):
    s = s.strip().replace("Z", "+00:00")
    if re.match(r".*T\d\d:\d\d\+", s):                       # 2026-12-02T23:00+00:00 -> add seconds
        s = s.replace("+", ":00+", 1)
    return int(datetime.fromisoformat(s).timestamp())


_RES = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


def resolution_seconds(res: str) -> int:
    m = _RES.match(res.strip())
    if not m:
        raise ValueError(f"unknown resolution {res}")
    d, h, mi = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60


def check_ack(root):
    """Acknowledgement documents carry errors or 'no matching data'."""
    if _local(root.tag) != "Acknowledgement_MarketDocument":
        return False
    reason = _child(root, "Reason")
    text = _text(reason, "text") or ""
    code = _text(reason, "code") or ""
    if "No matching data" in text or code == "999" and "matching" in text.lower():
        return True
    raise EntsoeError(f"ENTSO-E: {code} {text}".strip())


def parse_timeseries(xml_bytes: bytes):
    """Generic parser for price/flow/generation/load/reservoir documents.

    Returns a list of (meta, points) where points = [(ts, dur, value)].
    Curve type A03 may omit positions that repeat the previous value; those are filled in.
    """
    root = ET.fromstring(xml_bytes)
    if check_ack(root):
        return []
    out = []
    for ts_el in root:
        if _local(ts_el.tag) != "TimeSeries":
            continue
        meta = {
            "in": _text(ts_el, "inBiddingZone_Domain.mRID") or _text(ts_el, "in_Domain.mRID"),
            "out": _text(ts_el, "outBiddingZone_Domain.mRID") or _text(ts_el, "out_Domain.mRID"),
            "psr": _text(ts_el, "MktPSRType", "psrType"),
            "curve": _text(ts_el, "curveType"),
        }
        points = []
        for per in ts_el:
            if _local(per.tag) != "Period":
                continue
            start = _iso(_text(per, "timeInterval", "start"))
            end = _iso(_text(per, "timeInterval", "end"))
            dur = resolution_seconds(_text(per, "resolution"))
            vals = {}
            for p in per:
                if _local(p.tag) != "Point":
                    continue
                pos = int(_text(p, "position"))
                v = _text(p, "price.amount")
                if v is None:
                    v = _text(p, "quantity")
                if v is not None:
                    vals[pos] = float(v)
            n = max(1, (end - start) // dur)
            last = None
            for pos in range(1, n + 1):
                if pos in vals:
                    last = vals[pos]
                elif meta["curve"] != "A03" or last is None:
                    continue                                    # gap in an A01 curve stays a gap
                points.append((start + (pos - 1) * dur, dur, last))
        out.append((meta, points))
    return out


def finest(points):
    """When a response holds the same period at several resolutions (e.g. 15 and 60 min), keep the finest."""
    if not points:
        return points
    best = min(p[1] for p in points)
    fine = [p for p in points if p[1] == best]
    covered = [(p[0], p[0] + p[1]) for p in fine]
    lo, hi = min(c[0] for c in covered), max(c[1] for c in covered)
    return fine + [p for p in points if p[1] != best and not (lo <= p[0] < hi)]


def parse_unavailability(xml_bytes: bytes):
    """One A80 document -> dict with mrid, revision, status, rows=[(unit, psr, business, nominal, start, end, avail)]."""
    root = ET.fromstring(xml_bytes)
    if check_ack(root):
        return None
    doc = {
        "mrid": _text(root, "mRID"),
        "revision": int(_text(root, "revisionNumber") or 1),
        "status": _text(root, "docStatus", "value"),
        "rows": [],
    }
    for ts_el in root:
        if _local(ts_el.tag) != "TimeSeries":
            continue
        business = _text(ts_el, "businessType")
        res = None
        psr = nominal = unit = None
        for c in ts_el:
            name = _local(c.tag)
            if name == "production_RegisteredResource.name":
                unit = unit or (c.text or "").strip()
            elif name == "production_RegisteredResource.pSRType":
                psr = _text(c, "psrType")
                psr_res = _child(c, "powerSystemResources")
                if psr_res is not None:
                    unit = _text(psr_res, "name") or unit
                    nominal = _text(psr_res, "nominalP")
        nominal = float(nominal) if nominal else None
        for per in ts_el:
            if _local(per.tag) != "Available_Period":
                continue
            start = _iso(_text(per, "timeInterval", "start"))
            end = _iso(_text(per, "timeInterval", "end"))
            res = resolution_seconds(_text(per, "resolution"))
            pts = sorted(
                (int(_text(p, "position")), float(_text(p, "quantity")))
                for p in per if _local(p.tag) == "Point"
            )
            # Each point holds from its position until the next point (or the period end).
            for i, (pos, q) in enumerate(pts):
                s = start + (pos - 1) * res
                e = start + (pts[i + 1][0] - 1) * res if i + 1 < len(pts) else end
                doc["rows"].append((unit or "", psr, business, nominal, s, min(e, end), q))
    return doc


class Client:
    def __init__(self, token: str, timeout=90):
        self.token = token
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(UA)

    def get(self, params: dict) -> requests.Response:
        r = self.session.get(API_URL, params={"securityToken": self.token, **params}, timeout=self.timeout)
        if r.status_code == 401:
            raise EntsoeError("ENTSO-E: 401 unauthorized - check ENTSOE_TOKEN")
        if r.status_code == 429 or r.status_code >= 500:
            raise EntsoeError(f"ENTSO-E: HTTP {r.status_code}", retry=True)
        if r.status_code == 400:
            # 400 usually carries an Acknowledgement document; "no matching data" is not an error
            try:
                if check_ack(ET.fromstring(r.content)):
                    r._no_data = True
                    return r
            except ET.ParseError:
                pass
            raise EntsoeError(f"ENTSO-E: HTTP 400 {r.text[:300]}")
        r.raise_for_status()
        return r

    def series(self, params: dict):
        r = self.get(params)
        if getattr(r, "_no_data", False):
            return []
        return parse_timeseries(r.content)

    def unavailability(self, params: dict):
        """Yield parsed A80 documents, following ENTSO-E's 200-document offset paging."""
        offset = 0
        while True:
            r = self.get({**params, "offset": offset})
            if getattr(r, "_no_data", False):
                return
            if r.content[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                    names = z.namelist()
                    for name in names:
                        doc = parse_unavailability(z.read(name))
                        if doc:
                            yield doc
            else:
                doc = parse_unavailability(r.content)
                if doc:
                    yield doc
                return
            if len(names) < 200 or offset >= 4800:
                return
            offset += 200


def ecb_sek_per_eur(start_day: str):
    """Daily EUR/SEK reference rates from the ECB since start_day -> {YYYY-MM-DD: rate}."""
    r = requests.get(ECB_URL, params={"startPeriod": start_day, "format": "csvdata"}, timeout=60, headers=UA)
    r.raise_for_status()
    rates = {}
    for row in csv.DictReader(io.StringIO(r.text)):
        v = row.get("OBS_VALUE")
        if v:
            rates[row["TIME_PERIOD"]] = float(v)
    return rates
