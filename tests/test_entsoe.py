import io
import zipfile

import entsoe

NS = 'xmlns="urn:iec62325.351:tc57wg16:451-3:publicationdocument:7:3"'
A44 = f"""<Publication_MarketDocument {NS}>
<TimeSeries><curveType>A03</curveType><Period><timeInterval><start>2026-12-01T23:00Z</start><end>2026-12-02T01:00Z</end></timeInterval>
<resolution>PT15M</resolution><Point><position>1</position><price.amount>50.5</price.amount></Point>
<Point><position>3</position><price.amount>60</price.amount></Point><Point><position>8</position><price.amount>70</price.amount></Point></Period></TimeSeries>
<TimeSeries><curveType>A01</curveType><Period><timeInterval><start>2026-12-01T23:00Z</start><end>2026-12-02T01:00Z</end></timeInterval>
<resolution>PT60M</resolution><Point><position>1</position><price.amount>55</price.amount></Point>
<Point><position>2</position><price.amount>65</price.amount></Point></Period></TimeSeries></Publication_MarketDocument>"""

ACK = """<Acknowledgement_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-1:acknowledgementdocument:7:0">
<Reason><code>999</code><text>No matching data found for Data item</text></Reason></Acknowledgement_MarketDocument>"""


def a80(mrid, rev, status, avail):
    return f"""<Unavailability_MarketDocument xmlns="urn:iec62325.351:tc57wg16:451-6:outagedocument:3:0"><mRID>{mrid}</mRID>
<revisionNumber>{rev}</revisionNumber><docStatus><value>{status}</value></docStatus><TimeSeries><businessType>A53</businessType>
<production_RegisteredResource.name>Plant</production_RegisteredResource.name><production_RegisteredResource.pSRType><psrType>B14</psrType>
<powerSystemResources><name>Unit 4</name><nominalP unit="MAW">1100</nominalP></powerSystemResources></production_RegisteredResource.pSRType>
<Available_Period><timeInterval><start>2026-12-01T00:00Z</start><end>2026-12-10T00:00Z</end></timeInterval><resolution>PT1M</resolution>
<Point><position>1</position><quantity>{avail}</quantity></Point><Point><position>{4 * 1440 + 1}</position><quantity>1100</quantity></Point>
</Available_Period></TimeSeries></Unavailability_MarketDocument>"""


def test_a03_curve_is_filled_and_finest_resolution_wins():
    parsed = entsoe.parse_timeseries(A44.encode())
    pts = entsoe.finest(parsed[0][1] + parsed[1][1])
    assert len(pts) == 8 and all(d == 900 for _, d, _ in pts)
    assert [v for *_, v in pts] == [50.5, 50.5, 60, 60, 60, 60, 60, 70]


def test_no_matching_data_is_empty():
    assert entsoe.parse_timeseries(ACK.encode()) == []


def test_resolution():
    assert entsoe.resolution_seconds("PT15M") == 900
    assert entsoe.resolution_seconds("P7D") == 7 * 86400
    assert entsoe.resolution_seconds("PT1M") == 60


def test_unavailability_points_become_periods():
    doc = entsoe.parse_unavailability(a80("D1", 2, "A05", 0).encode())
    assert doc["mrid"] == "D1" and doc["revision"] == 2
    (u1, psr, _b, nom, s1, e1, av1), (_u, _p, _b2, _n, s2, e2, av2) = doc["rows"]
    assert u1 == "Unit 4" and psr == "B14" and nom == 1100
    assert av1 == 0 and av2 == 1100 and e1 == s2 and e2 - s1 == 9 * 86400


def test_outage_revisions_and_cancellations(conn):
    import entsoe_retriever as R
    docs = [entsoe.parse_unavailability(a80("D1", 1, "A05", 500).encode()),
            entsoe.parse_unavailability(a80("D1", 2, "A05", 0).encode()),
            entsoe.parse_unavailability(a80("D2", 1, "A09", 0).encode())]
    R.store_outages(conn, {"zone": "SE3"}, docs)
    rows = conn.execute("SELECT mrid, revision, avail_mw FROM outages ORDER BY start_ts").fetchall()
    assert rows == [("D1", 2, 0.0), ("D1", 2, 1100.0)]
    # an older revision arriving later is ignored
    R.store_outages(conn, {"zone": "SE3"}, [docs[0]])
    assert conn.execute("SELECT DISTINCT revision FROM outages").fetchall() == [(2,)]


def test_zip_paging_client(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.xml", a80("D1", 1, "A05", 0))

    class Resp:
        status_code = 200
        content = buf.getvalue()
        text = ""

        def raise_for_status(self):
            pass

    c = entsoe.Client("token")
    monkeypatch.setattr(c.session, "get", lambda *a, **k: Resp())
    assert [d["mrid"] for d in c.unavailability({})] == ["D1"]
