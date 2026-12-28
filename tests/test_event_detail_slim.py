"""Tests for the Event Detail slim-store adapter (Dan, 2026-11-30).

The slim store (event_details.sqlite, built by the
data-platform repo's event_detail_store_build) is a projection
of the same events the mirror carries, so a paired fixture —
the same planted events encoded both ways — must yield
byte-identical payloads from either source. The planted set
mirrors tests/test_event_detail.py's fixture, with one
deliberate difference: every event's actor2_parent_code equals
its actor2's parent_code, because that identity (verified on
the real span, 2026-11-25) is what lets the slim store carry
the parent once on ed_actors instead of per event.

Also covered: slim preferred when both are configured,
mirror fallback when the slim file is missing (named in the
provenance), slim serving with no mirror configured at all,
and the 503s when no database is usable.
"""

import json
import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

# (date, cameo, geo_id, a1, a2, parent2, sources, articles,
#  mentions, tone, url) — dyad AAA->BBB, as-of 2026-09-30;
# the geo-country restriction drops event 6 (geo in CCC) and
# the window drops event 5 (Aug 1), leaving 6 events.
EVENTS = [
    ("2026-09-30", "190", 1, 2, 5, "BBB:GOV-.-.", 2, 4, 6, -6.0,
     "https://news.example.com/x"),
    ("2026-09-29", "030", 1, 2, 4, None, 1, 1, 2, 1.0,
     "https://other.org/y"),
    ("2026-09-25", "999", 2, 1, 5, "BBB:GOV-.-.", 1, 2, 3, -8.0,
     None),
    ("2026-09-10", "190", 3, 3, 5, "BBB:GOV-.-.", 3, 3, 3, -3.0,
     "https://news.example.com/z"),
    ("2026-08-01", "190", 1, 2, 5, "BBB:GOV-.-.", 9, 9, 9, 9.0,
     "https://old.example.com/"),
    ("2026-09-28", "190", 4, 2, 5, "BBB:GOV-.-.", 5, 5, 5, -1.0,
     "https://news.example.com/w"),
    ("2026-09-12", "030", 3, 3, 5, "BBB:GOV-.-.", 1, 1, 1, 0.0,
     "https://other.org/a"),
    ("2026-09-15", "030", 3, 3, 5, "BBB:GOV-.-.", 2, 2, 2, 2.0,
     "https://third.io/b"),
]
# (id, full_name, country, adm1, lat, lon, type)
GEOS = [
    (1, "City One", "AAA", "AA1", 10.0, 20.0, "WORLD_CITY"),
    (2, "B-Land", "BBB", "BB", 30.0, 40.0, "COUNTRY"),
    (3, "City Two", "AAA", "AA2", 11.0, 21.0, "WORLD_CITY"),
    (4, "Far City", "CCC", "CC1", 0.0, 0.0, "WORLD_CITY"),
]
# (id, full_name, subtype1_code, parent_code); actor 5 is the
# only actor2 with events, and its parent matches every
# event's actor2_parent_code above.
ACTORS = [
    (1, "AAALAND", None, None),
    (2, "CAPITAL CITY", "GOV", "AAA:GOV-.-."),
    (3, "GENERAL SOMEONE", "MIL", "AAA:MIL-.-."),
    (4, "BBBLAND", None, None),
    (5, "TARGET CITY", "GOV", "BBB:GOV-.-."),
    (6, "AAALANDIAN", None, None),
]


def _enc(iso: str) -> int:
    """ed_events.d: the builder's encode_date."""
    return date.fromisoformat(iso).toordinal() + 1721424


def _domain(url):
    """The builder's extract_domain (the endpoint's rule)."""
    if not url or "://" not in url:
        return None
    domain = url.split("://", 1)[-1].split("/", 1)[0].lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def _build_mirror(path, events=EVENTS):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE gdelt_geos (id INTEGER, full_name TEXT,"
        " country_code TEXT, adm1_code TEXT, latitude REAL,"
        " longitude REAL, type_code TEXT)")
    con.executemany(
        "INSERT INTO gdelt_geos VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(g[0], g[1], g[2], g[3], g[4], g[5], g[6]) for g in GEOS],
    )
    con.execute(
        "CREATE TABLE gdelt_actors (id INTEGER, full_name TEXT,"
        " country_code TEXT, type_code TEXT, subtype1_code TEXT,"
        " parent_code TEXT)")
    con.executemany(
        "INSERT INTO gdelt_actors VALUES (?, ?, ?, ?, ?, ?)",
        [(a[0], a[1], a[3].split(":")[0] if a[3] else None,
          None, a[2], a[3]) for a in ACTORS],
    )
    con.execute(
        "CREATE TABLE gdelt_codes_country"
        " (code TEXT, full_name TEXT)")
    con.executemany(
        "INSERT INTO gdelt_codes_country VALUES (?, ?)",
        [("AAA", "Aaaland"), ("BBB", "Bbbland")],
    )
    con.execute(
        "CREATE TABLE gdelt_codes_actor_subtype"
        " (code TEXT, label TEXT)")
    con.executemany(
        "INSERT INTO gdelt_codes_actor_subtype VALUES (?, ?)",
        [("GOV", "Government"), ("MIL", "Military")],
    )
    con.execute(
        "CREATE TABLE gdelt_events_core (id INTEGER,"
        " event_date DATE, cameo_code TEXT, geo_id REAL,"
        " actor1_id INTEGER, actor2_id INTEGER,"
        " actor1_country_code TEXT, actor2_country_code TEXT,"
        " actor2_parent_code TEXT, min_num_sources INTEGER,"
        " min_num_articles INTEGER, min_num_mentions INTEGER,"
        " init_avg_tone REAL, init_source_url TEXT)")
    con.executemany(
        "INSERT INTO gdelt_events_core VALUES"
        " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(i + 1, e[0], e[1], float(e[2]), e[3], e[4], "AAA",
          "BBB", e[5], e[6], e[7], e[8], e[9], e[10])
         for i, e in enumerate(events)],
    )
    con.commit()
    con.close()


def _build_slim(path, events=EVENTS):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE ed_geos (id INTEGER PRIMARY KEY,"
        " full_name TEXT, adm1_code TEXT, type_code TEXT,"
        " latitude REAL, longitude REAL, country_code TEXT)")
    con.executemany(
        "INSERT INTO ed_geos VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(g[0], g[1], g[3], g[6], g[4], g[5], g[2]) for g in GEOS],
    )
    con.execute(
        "CREATE TABLE ed_actors (id INTEGER PRIMARY KEY,"
        " full_name TEXT, subtype1_code TEXT, parent_code TEXT)")
    con.executemany(
        "INSERT INTO ed_actors VALUES (?, ?, ?, ?)", ACTORS)
    con.execute(
        "CREATE TABLE gdelt_codes_country"
        " (code TEXT, full_name TEXT)")
    con.executemany(
        "INSERT INTO gdelt_codes_country VALUES (?, ?)",
        [("AAA", "Aaaland"), ("BBB", "Bbbland")],
    )
    con.execute(
        "CREATE TABLE gdelt_codes_actor_subtype"
        " (code TEXT, label TEXT)")
    con.executemany(
        "INSERT INTO gdelt_codes_actor_subtype VALUES (?, ?)",
        [("GOV", "Government"), ("MIL", "Military")],
    )
    domains: dict[str, int] = {}
    rows = []
    for e in events:
        domain = _domain(e[10])
        domain_id = None
        if domain is not None:
            domain_id = domains.setdefault(
                domain, len(domains) + 1)
        rows.append((_enc(e[0]), "AAA", "BBB", e[1], e[2], e[3],
                     e[4], e[6], e[7], e[8], e[9], domain_id))
    con.execute(
        "CREATE TABLE ed_domains (id INTEGER PRIMARY KEY,"
        " domain TEXT UNIQUE)")
    con.executemany(
        "INSERT INTO ed_domains VALUES (?, ?)",
        [(i, d) for d, i in domains.items()])
    con.execute(
        "CREATE TABLE ed_events (d INTEGER NOT NULL,"
        " iso1 TEXT NOT NULL, iso2 TEXT NOT NULL, cameo TEXT,"
        " geo_id INTEGER, a1 INTEGER, a2 INTEGER,"
        " sources INTEGER, articles INTEGER, mentions INTEGER,"
        " tone REAL, domain_id INTEGER)")
    con.executemany(
        "INSERT INTO ed_events VALUES"
        " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.execute(
        "CREATE INDEX idx_ed_dyad_date ON ed_events (iso1, iso2, d)")
    con.commit()
    con.close()


@pytest.fixture()
def paired(tmp_path, monkeypatch):
    """Both stores planted with the same events, plus the
    crosswalk/sets files. Env is NOT set here — each test
    configures the combination it exercises."""
    mirror = tmp_path / "mirror.sqlite"
    slim = tmp_path / "event_details.sqlite"
    _build_mirror(mirror)
    _build_slim(slim)
    tokens = tmp_path / "cameo_tokens.json"
    tokens.write_text(
        json.dumps([
            {"code": "190", "label": "Fight", "p1": 0, "p2": 0,
             "p3": 0, "p4": 0, "p5": 1},
            {"code": "030", "label": "Express intent", "p1": 0.5,
             "p2": 0.3, "p3": 0.2, "p4": 0, "p5": 0},
        ]),
        encoding="utf-8",
    )
    groups = tmp_path / "cameo_groups.json"
    groups.write_text(
        json.dumps({
            "escalatory": ["190"], "instability": ["190"],
            "stability": ["030"], "deescalatory": [],
            "critical_incidents": ["190"],
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("DDA_SIMPLEXES_JSON", str(tokens))
    monkeypatch.setenv("DDA_SETS_JSON", str(groups))
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    monkeypatch.delenv("EVENT_DETAIL_MAX_EVENTS", raising=False)
    return {"mirror": mirror, "slim": slim}


def _client(monkeypatch, *, mirror=None, slim=None):
    if mirror is None:
        monkeypatch.delenv("MIRROR_SQLITE", raising=False)
    else:
        monkeypatch.setenv("MIRROR_SQLITE", str(mirror))
    if slim is None:
        monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    else:
        monkeypatch.setenv("EVENT_DETAIL_SQLITE", str(slim))
    return TestClient(create_app())


def _get(client, **params):
    resp = client.get("/dev/event-detail", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_slim_payload_matches_mirror(paired, monkeypatch):
    via_mirror = _get(
        _client(monkeypatch, mirror=paired["mirror"]),
        iso1="AAA", iso2="BBB")
    via_slim = _get(
        _client(monkeypatch, slim=paired["slim"]),
        iso1="AAA", iso2="BBB")
    # No as_of passed: the latest-date resolution ran on both
    # stores (max(event_date) vs max(d) decoded).
    assert via_slim["data"]["as_of"] == "2026-09-30"
    assert via_slim["data"] == via_mirror["data"]
    assert via_slim["data"]["windows"]["28"]["n_events"] == 6
    assert "slim event store" in \
        via_slim["provenance"]["message"]
    assert "poc_base mirror" in \
        via_mirror["provenance"]["message"]


def test_slim_group_matches_mirror(paired, monkeypatch):
    mirror_client = _client(monkeypatch, mirror=paired["mirror"])
    slim_client = _client(monkeypatch, slim=paired["slim"])
    for kind, key in (("outlet", "news.example.com"),
                      ("geo", "1"),
                      ("subtype", "GOV"),
                      ("actor_target", "TARGET CITY")):
        params = dict(iso1="AAA", iso2="BBB", as_of="2026-09-30",
                      window="28", kind=kind, key=key)
        a = mirror_client.get("/dev/event-detail/group",
                              params=params)
        b = slim_client.get("/dev/event-detail/group",
                            params=params)
        assert a.status_code == b.status_code == 200, b.text
        assert b.json()["data"] == a.json()["data"], kind


def test_slim_preferred_when_both_configured(paired, monkeypatch,
                                             tmp_path):
    # A mirror planted WITHOUT the last event: if the mirror
    # served, the 28d count would be 5, not 6.
    other = tmp_path / "mirror_fewer.sqlite"
    _build_mirror(other, events=EVENTS[:-1])
    body = _get(
        _client(monkeypatch, mirror=other, slim=paired["slim"]),
        iso1="AAA", iso2="BBB", as_of="2026-09-30")
    assert body["data"]["windows"]["28"]["n_events"] == 6
    assert "slim event store" in body["provenance"]["message"]


def test_mirror_fallback_when_slim_file_missing(paired,
                                                monkeypatch):
    body = _get(
        _client(monkeypatch, mirror=paired["mirror"],
                slim=paired["slim"].with_name("nope.sqlite")),
        iso1="AAA", iso2="BBB", as_of="2026-09-30")
    assert body["data"]["windows"]["28"]["n_events"] == 6
    assert "mirror fallback" in body["provenance"]["message"]


def test_no_database_configured_503(paired, monkeypatch):
    client = _client(monkeypatch)
    resp = client.get("/dev/event-detail",
                      params={"iso1": "AAA", "iso2": "BBB"})
    assert resp.status_code == 503
    error = resp.json()["error"]
    assert error["code"] == "db_missing"
    assert "MIRROR_SQLITE" in error["message"]


def test_slim_configured_but_missing_and_no_mirror_503(
        paired, monkeypatch):
    client = _client(
        monkeypatch, slim=paired["slim"].with_name("nope.sqlite"))
    resp = client.get("/dev/event-detail",
                      params={"iso1": "AAA", "iso2": "BBB"})
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "db_missing"


# --- DuckDB arm (Dan, 2026-12-28) -------------------------------------
# The slim store served as a .duckdb file: the slim branch's
# SQL decoded ed_events.d with SQLite's date(d + 0.5), which
# DuckDB cannot execute (the addition promotes to DECIMAL and
# DuckDB has no DECIMAL -> DATE cast), so every event-detail
# read 503'd under a DuckDB slim store while the SQLite arm
# served fine. The decode now happens in Python; these tests
# pin payload equality across the two engines for both
# event-detail endpoints — the coverage hole that let the
# SQLite-only form ship (the DuckDB A/B battery covered
# /dev/health on a slim DuckDB store but never event-detail).

duckdb = pytest.importorskip("duckdb")

from test_duckdb_engine import _to_duckdb  # noqa: E402


def test_slim_duckdb_payload_matches_sqlite(paired, monkeypatch,
                                            tmp_path):
    twin = _to_duckdb(paired["slim"],
                      tmp_path / "event_details.duckdb")
    via_sqlite = _get(
        _client(monkeypatch, slim=paired["slim"]),
        iso1="AAA", iso2="BBB")
    via_duckdb = _get(
        _client(monkeypatch, slim=twin),
        iso1="AAA", iso2="BBB")
    assert via_duckdb["data"] == via_sqlite["data"]
    assert via_duckdb["data"]["windows"]["28"]["n_events"] == 6
    assert "slim event store" in \
        via_duckdb["provenance"]["message"]


def test_slim_duckdb_group_matches_sqlite(paired, monkeypatch,
                                          tmp_path):
    twin = _to_duckdb(paired["slim"],
                      tmp_path / "event_details.duckdb")
    lite_client = _client(monkeypatch, slim=paired["slim"])
    duck_client = _client(monkeypatch, slim=twin)
    for kind, key in (("outlet", "news.example.com"),
                      ("geo", "1"),
                      ("subtype", "GOV"),
                      ("actor_target", "TARGET CITY")):
        params = dict(iso1="AAA", iso2="BBB", as_of="2026-09-30",
                      window="28", kind=kind, key=key)
        a = lite_client.get("/dev/event-detail/group",
                            params=params)
        b = duck_client.get("/dev/event-detail/group",
                            params=params)
        assert a.status_code == b.status_code == 200, b.text
        assert b.json()["data"] == a.json()["data"], kind
