"""Tests for the DDA slim-store adapter (Dan, 2026-11-30).

The slim event store (EVENT_DETAIL_SQLITE) carries the
sidecar's dda table verbatim, so DDA reads resolve through
config.dda_db: slim when configured and present, the sidecar
(DDA_SQLITE) as fallback, the served source named in the dev
endpoints' provenance and in the payload stamp (the slim
store's _ed_meta, mapped into the sidecar idiom by
fetch_sidecar_meta). /dev/health was deliberately NOT part
of the adapter at first (2026-11-30: its cross-store checks
kept reading the sidecar); since 2026-12-22 (Dan) health
resolves its sources as served, like every other reader —
see test_health_follows_served_sources below.

Same discipline as test_dev_dda.py: small SQLite fixtures in
a temporary directory, monkeypatched environment per test.
"""

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import create_app
from v2_fixture import convert_db

# The test_dev_dda row shape: AAA_BBB on 2026-09-28 and
# 2026-09-30 (09-29 a gap day), code 040 mapped-but-unset.
DDA_ROWS = [
    (1, "AAA", "BBB", "2026-09-28", "010", 4),
    (2, "AAA", "BBB", "2026-09-28", "020", 6),
    (3, "AAA", "BBB", "2026-09-28", "030", 10),
    (4, "AAA", "BBB", "2026-09-30", "010", 9),
    (5, "AAA", "BBB", "2026-09-30", "999", 3),
    (6, "AAA", "BBB", "2026-09-30", "040", 6),
]

SIDECAR_STAMP = {
    "source_dump": "fixture.sql",
    "built_at_utc": "2026-10-01T00:00:00+00:00",
    "dda_rows": "6",
    "obs_min": "2026-09-28",
    "obs_max": "2026-09-30",
}

SLIM_ED_META = {
    "source_dump": "fixture_db",
    "built_at_utc": "2026-11-25T00:00:00+00:00",
    "source_db": "fixture_db (test)",
    "builder": "test builder",
    "rows:dda": "6",
    "rows:ed_events": "18",
}

# What fetch_sidecar_meta must produce from SLIM_ED_META:
# sidecar-idiom keys, obs range read from the dda table.
SLIM_STAMP = {
    "served_from": "slim event store",
    "source_dump": "fixture_db",
    "built_at_utc": "2026-11-25T00:00:00+00:00",
    "source_db": "fixture_db (test)",
    "builder": "test builder",
    "dda_rows": "6",
    "obs_min": "2026-09-28",
    "obs_max": "2026-09-30",
}


def _plant_dda(path: Path, rows, meta_table: str | None,
               meta: dict | None) -> Path:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE dda (id INTEGER, iso1 TEXT, iso2 TEXT,"
        " obs_date DATE, cameo_code TEXT, obs_count INTEGER)"
    )
    con.execute(
        "CREATE INDEX idx_dda_dyad_date ON dda (iso1, iso2, obs_date)"
    )
    con.executemany("INSERT INTO dda VALUES (?, ?, ?, ?, ?, ?)", rows)
    if meta_table is not None:
        con.execute(f"CREATE TABLE {meta_table} (key TEXT, value TEXT)")
        con.executemany(
            f"INSERT INTO {meta_table} VALUES (?, ?)",
            sorted((meta or {}).items()),
        )
    con.commit()
    con.close()
    return path


def _write_jsons(tmp_path: Path) -> tuple[Path, Path]:
    sets = tmp_path / "cameo_groups.json"
    sets.write_text(
        json.dumps(
            {
                "escalatory": ["010", "020"],
                "instability": [],
                "stability": ["030"],
                "deescalatory": [],
                "critical_incidents": [],
            }
        ),
        encoding="utf-8",
    )
    tokens = tmp_path / "cameo_tokens.json"
    tokens.write_text(
        json.dumps(
            [
                {"code": "010", "p1": 0, "p2": 0, "p3": 0.2,
                 "p4": 0.3, "p5": 0.5},
                {"code": "020", "p1": 0, "p2": 0, "p3": 0.2,
                 "p4": 0.3, "p5": 0.5},
                {"code": "030", "p1": 0.5, "p2": 0.3, "p3": 0.2,
                 "p4": 0, "p5": 0},
                {"code": "040", "p1": None, "p2": None, "p3": None,
                 "p4": None, "p5": None},
            ]
        ),
        encoding="utf-8",
    )
    return sets, tokens


def _client(tmp_path, monkeypatch, *, slim: Path | None,
            sidecar: Path | None) -> TestClient:
    sets, tokens = _write_jsons(tmp_path)
    if slim is not None:
        monkeypatch.setenv("EVENT_DETAIL_SQLITE", str(slim))
    else:
        monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    if sidecar is not None:
        monkeypatch.setenv("DDA_SQLITE", str(sidecar))
    else:
        monkeypatch.delenv("DDA_SQLITE", raising=False)
    monkeypatch.setenv("DDA_SETS_JSON", str(sets))
    monkeypatch.setenv("DDA_SIMPLEXES_JSON", str(tokens))
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    return TestClient(create_app())


DAILY_URL = "/dev/dda-daily?iso1=AAA&iso2=BBB&as_of=2026-09-30&window=3"


def test_resolver_precedence(tmp_path, monkeypatch):
    slim = _plant_dda(tmp_path / "slim.sqlite", DDA_ROWS,
                      "_ed_meta", SLIM_ED_META)
    sidecar = _plant_dda(tmp_path / "sidecar.sqlite", DDA_ROWS,
                         "_sidecar_meta", SIDECAR_STAMP)
    missing = tmp_path / "nope.sqlite"

    monkeypatch.setenv("EVENT_DETAIL_SQLITE", str(slim))
    monkeypatch.setenv("DDA_SQLITE", str(sidecar))
    assert config.dda_db() == (slim, "slim", False)

    monkeypatch.setenv("EVENT_DETAIL_SQLITE", str(missing))
    assert config.dda_db() == (sidecar, "sidecar", True)

    monkeypatch.delenv("EVENT_DETAIL_SQLITE")
    assert config.dda_db() == (sidecar, "sidecar", False)

    monkeypatch.setenv("EVENT_DETAIL_SQLITE", str(missing))
    monkeypatch.delenv("DDA_SQLITE")
    assert config.dda_db() == (missing, "slim", False)

    monkeypatch.delenv("EVENT_DETAIL_SQLITE")
    assert config.dda_db() == (None, "sidecar", False)


def test_daily_from_slim_matches_sidecar(tmp_path, monkeypatch):
    sidecar = _plant_dda(tmp_path / "sidecar.sqlite", DDA_ROWS,
                         "_sidecar_meta", SIDECAR_STAMP)
    slim = _plant_dda(tmp_path / "slim.sqlite", DDA_ROWS,
                      "_ed_meta", SLIM_ED_META)

    plain = _client(tmp_path, monkeypatch, slim=None, sidecar=sidecar)
    r_plain = plain.get(DAILY_URL)
    assert r_plain.status_code == 200
    assert r_plain.json()["data"]["sidecar"] == SIDECAR_STAMP
    assert r_plain.json()["provenance"]["message"] == (
        "DEV ONLY — not part of the v1 contract."
    )

    # The sidecar path points at a file that does not exist:
    # only the slim store can serve this response.
    via_slim = _client(
        tmp_path, monkeypatch, slim=slim,
        sidecar=tmp_path / "absent_sidecar.sqlite",
    )
    r_slim = via_slim.get(DAILY_URL)
    assert r_slim.status_code == 200
    assert r_slim.json()["data"]["rows"] == (
        r_plain.json()["data"]["rows"]
    )
    assert r_slim.json()["data"]["sidecar"] == SLIM_STAMP
    assert r_slim.json()["provenance"]["message"] == (
        "DEV ONLY — not part of the v1 contract."
        " DDA served from the slim event store."
    )


def test_slim_preferred_over_sidecar(tmp_path, monkeypatch):
    # The sidecar's copy disagrees (09-30 code 010 at 99, not
    # 9): the slim store's numbers must win.
    altered = [
        row if row[0] != 4 else (4, "AAA", "BBB", "2026-09-30",
                                 "010", 99)
        for row in DDA_ROWS
    ]
    sidecar = _plant_dda(tmp_path / "sidecar.sqlite", altered,
                         "_sidecar_meta", SIDECAR_STAMP)
    slim = _plant_dda(tmp_path / "slim.sqlite", DDA_ROWS,
                      "_ed_meta", SLIM_ED_META)
    client = _client(tmp_path, monkeypatch, slim=slim,
                     sidecar=sidecar)
    r = client.get(DAILY_URL)
    assert r.status_code == 200
    d30 = r.json()["data"]["rows"][-1]
    assert d30["volume_total"] == 18
    assert d30["per_set_share"]["escalatory"] == pytest.approx(0.6)


def test_fallback_to_sidecar(tmp_path, monkeypatch):
    sidecar = _plant_dda(tmp_path / "sidecar.sqlite", DDA_ROWS,
                         "_sidecar_meta", SIDECAR_STAMP)
    client = _client(
        tmp_path, monkeypatch, slim=tmp_path / "absent_slim.sqlite",
        sidecar=sidecar,
    )
    r = client.get(DAILY_URL)
    assert r.status_code == 200
    assert r.json()["data"]["sidecar"] == SIDECAR_STAMP
    assert "sidecar fallback" in (
        r.json()["provenance"]["message"]
    )


def test_lc07_stamp_from_slim(tmp_path, monkeypatch):
    slim = _plant_dda(tmp_path / "slim.sqlite", DDA_ROWS,
                      "_ed_meta", SLIM_ED_META)
    client = _client(
        tmp_path, monkeypatch, slim=slim,
        sidecar=tmp_path / "absent_sidecar.sqlite",
    )
    r = client.get("/lc/lc-07?iso1=AAA&iso2=BBB&as_of=2026-09-30")
    assert r.status_code == 200
    stamp = r.json()["data"]["sidecar"]
    assert stamp["served_from"] == "slim event store"
    assert stamp["dda_rows"] == "6"
    # The LC provenance message stays the fixed LC string.
    assert r.json()["provenance"]["message"].startswith("LC DEV ONLY")


# ------------------------------------------------------------------
# /dev/health follows the served sources (Dan, 2026-12-22;
# supersedes the 2026-11-30 stay-on-the-sidecar scoping).
# Fixture mirrors test_health.py's calendar and dyads.
# ------------------------------------------------------------------

H_START = date(2026, 9, 2)
H_END = date(2026, 9, 30)
H_ROLLUP_DYADS = [
    ("A", "B", 100, "hot"),
    ("C", "D", 50, "steady"),
    ("E", "F", 30, "drifting"),
    ("G", "H", 0, "insufficient"),
    ("K", "L", 10, "insufficient"),
    ("I", "J", 0, "insufficient"),
]


def _h_days():
    day = H_START
    while day <= H_END:
        yield day
        day += timedelta(days=1)


@pytest.fixture()
def health_with_slim(tmp_path, monkeypatch):
    rollup = tmp_path / "rollup.sqlite"
    con = sqlite3.connect(rollup)
    con.execute(
        "CREATE TABLE dyad_status_rollup (iso1 TEXT, iso2 TEXT,"
        " as_of TEXT, v_7d REAL, temperature REAL, label TEXT,"
        " vintage INTEGER, build_id TEXT)"
    )
    for day in _h_days():
        for iso1, iso2, v_7d, label in H_ROLLUP_DYADS:
            lab = label
            if (iso1, iso2) == ("I", "J") and day == date(2026, 9, 29):
                lab = "atypical"
            con.execute(
                "INSERT INTO dyad_status_rollup VALUES (?, ?, ?, ?,"
                " 0.5, ?, 366, 'test-build')",
                (iso1, iso2, day.isoformat(), v_7d, lab),
            )
    con.commit()
    con.close()
    convert_db(rollup)

    dda = tmp_path / "dda.sqlite"
    con = sqlite3.connect(dda)
    con.execute(
        "CREATE TABLE dda (iso1 TEXT, iso2 TEXT, obs_date TEXT,"
        " cameo_code TEXT, obs_count INTEGER)"
    )
    for day in _h_days():
        if day == date(2026, 9, 27):
            continue
        for iso1, iso2 in (("A", "B"), ("C", "D"), ("E", "F")):
            con.execute(
                "INSERT INTO dda VALUES (?, ?, ?, '001', 1)",
                (iso1, iso2, day.isoformat()),
            )
    con.commit()
    con.close()

    mirror = tmp_path / "mirror.sqlite"
    con = sqlite3.connect(mirror)
    con.execute(
        "CREATE TABLE gdelt_events_core (event_date TEXT,"
        " actor1_country_code TEXT, actor2_country_code TEXT,"
        " is_root_event INTEGER)"
    )
    for day in _h_days():
        if day == date(2026, 9, 27):
            continue
        for a1, a2 in (("A", "B"), ("C", "D"), ("E", "F")):
            con.execute(
                "INSERT INTO gdelt_events_core VALUES (?, ?, ?, 1)",
                (day.isoformat(), a1, a2),
            )
        con.execute(
            "INSERT INTO gdelt_events_core VALUES (?, 'X', 'X', 1)",
            (day.isoformat(),),
        )
        con.execute(
            "INSERT INTO gdelt_events_core VALUES (?, NULL, 'B', 0)",
            (day.isoformat(),),
        )
    con.commit()
    con.close()

    # A slim store whose dda table and ed_events give
    # unmistakably different health numbers (one dyad,
    # obs_count 500; two events a day) from the sidecar's
    # and mirror's, so the test proves which file health
    # actually read.
    slim = tmp_path / "slim.sqlite"
    con = sqlite3.connect(slim)
    con.execute(
        "CREATE TABLE dda (iso1 TEXT, iso2 TEXT, obs_date TEXT,"
        " cameo_code TEXT, obs_count INTEGER)"
    )
    con.execute(
        "CREATE TABLE ed_events (d INTEGER, iso1 TEXT,"
        " iso2 TEXT, cameo TEXT, geo_id INTEGER, a1 INTEGER,"
        " a2 INTEGER, sources INTEGER, articles INTEGER,"
        " mentions INTEGER, tone REAL, domain_id INTEGER)"
    )
    for day in _h_days():
        con.execute(
            "INSERT INTO dda VALUES ('Z', 'Z', ?, '001', 500)",
            (day.isoformat(),),
        )
        jd = day.toordinal() + 1721424
        for _ in range(2):
            con.execute(
                "INSERT INTO ed_events VALUES (?, 'Z', 'Y',"
                " '001', NULL, NULL, NULL, 1, 1, 1, 0.0, NULL)",
                (jd,),
            )
    con.commit()
    con.close()

    monkeypatch.setenv("ROLLUP_SQLITE", str(rollup))
    monkeypatch.setenv("DDA_SQLITE", str(dda))
    monkeypatch.setenv("MIRROR_SQLITE", str(mirror))
    monkeypatch.setenv("EVENT_DETAIL_SQLITE", str(slim))
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    return TestClient(create_app())


def test_health_follows_served_sources(health_with_slim):
    resp = health_with_slim.get(
        "/dev/health", params={"as_of": "2026-09-30",
                               "api_version": "1"}
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    # The slim store's numbers, not the sidecar's/mirror's:
    # DDA records 1 row (sum 500), events 2 a day — health
    # resolves both through the served-source resolvers
    # since 2026-12-22.
    assert data["dda"]["records"]["count"] == 1
    assert data["cross_store"]["dda_events_sum"] == 500
    assert data["poc_base"]["events"]["count"] == 2
    assert data["provenance"]["dda_source"] == "slim"
    assert data["provenance"]["events_source"] == "slim"
