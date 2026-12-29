"""Transport A/B battery: HTTP routes vs the in-process connector.

The design rule for the standalone transport (see
docs/STANDALONE_TRANSPORT_DESIGN.md) is that the two transports
cannot drift, because both are thin adapters over
app/service.py. This battery is the standing proof: every case
runs the same operation through the FastAPI TestClient and
through app.local_connector.LocalConnector against the same
fixture stores and asserts the outcomes are identical — same
status, same envelope (provenance, warnings, data, error).

Fixture discipline matches the rest of the suite: small SQLite
fixtures in a temporary directory, environment monkeypatched per
test, no real products read.
"""

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import service
from app.local_connector import LocalConnector
from app.main import create_app
from test_api import COLUMNS, _col_type, _row
from v2_fixture import convert_db


@pytest.fixture()
def rollup_path(tmp_path: Path) -> Path:
    """A small v2 rollup: five dyads at 2026-09-30 (one per
    label) plus a 3-day USA_IRN history."""
    path = tmp_path / "rollup_poc_base.sqlite"
    conn = sqlite3.connect(path)
    cols_sql = ", ".join(f'"{c}" {_col_type(c)}' for c in COLUMNS)
    conn.execute(f"CREATE TABLE dyad_status_rollup ({cols_sql})")
    rows = [
        _row("USA", "GBR", "2026-09-30", "steady", 0.1, ()),
        _row("USA", "FRA", "2026-09-30", "atypical", 0.2,
             ("atypical",)),
        _row("USA", "CAN", "2026-09-30", "drifting", 0.3,
             ("drifting",)),
        _row("USA", "IRN", "2026-09-30", "hot", 0.6, ("hot",),
             max_exc45=0.80, max_exc45_set="critical_incidents"),
        _row("USA", "MEX", "2026-09-30", "insufficient", 0.0,
             ("insufficient",)),
        _row("USA", "IRN", "2026-09-29", "drifting", 0.4,
             ("drifting",), anomaly=(2.0, 1.8, 3.5),
             max_exc45=0.45, max_exc45_set="instability"),
        _row("USA", "IRN", "2026-09-28", "steady", 0.35, (),
             anomaly=(0.5, 0.4, 1.0), max_exc45=0.10,
             max_exc45_set="escalatory"),
    ]
    placeholders = ", ".join("?" * len(COLUMNS))
    for row in rows:
        conn.execute(
            f"INSERT INTO dyad_status_rollup ({', '.join(COLUMNS)}) "
            f"VALUES ({placeholders})",
            [row[c] for c in COLUMNS],
        )
    conn.commit()
    conn.close()
    convert_db(path)
    return path


@pytest.fixture()
def rollup_env(rollup_path, monkeypatch):
    monkeypatch.setenv("ROLLUP_SQLITE", str(rollup_path))
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    return TestClient(create_app()), LocalConnector()


@pytest.fixture()
def dda_env(tmp_path, monkeypatch):
    """The test_dev_dda sidecar shape: 3 days, 1 gap day, one
    dyad, plus the sets/tokens JSON files."""
    db = tmp_path / "dda.sqlite"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE dda (id INTEGER, iso1 TEXT, iso2 TEXT,"
        " obs_date DATE, cameo_code TEXT, obs_count INTEGER)"
    )
    con.execute(
        "CREATE INDEX idx_dda_dyad_date ON dda (iso1, iso2, obs_date)"
    )
    rows = [
        (1, "AAA", "BBB", "2026-09-28", "010", 4),
        (2, "AAA", "BBB", "2026-09-28", "020", 6),
        (3, "AAA", "BBB", "2026-09-28", "030", 10),
        (4, "AAA", "BBB", "2026-09-30", "010", 9),
        (5, "AAA", "BBB", "2026-09-30", "999", 3),
        (6, "AAA", "BBB", "2026-09-30", "040", 6),
    ]
    con.executemany("INSERT INTO dda VALUES (?, ?, ?, ?, ?, ?)", rows)
    con.execute("CREATE TABLE _sidecar_meta (key TEXT, value TEXT)")
    con.executemany(
        "INSERT INTO _sidecar_meta VALUES (?, ?)",
        [("dda_rows", "6"), ("obs_max", "2026-09-30")],
    )
    con.commit()
    con.close()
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
    monkeypatch.setenv("DDA_SQLITE", str(db))
    monkeypatch.setenv("DDA_SETS_JSON", str(sets))
    monkeypatch.setenv("DDA_SIMPLEXES_JSON", str(tokens))
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    return TestClient(create_app()), LocalConnector()


def _http(client: TestClient, method: str, path: str, **kw):
    resp = client.request(method, path, **kw)
    return resp.status_code, resp.json()


def _local(fn, *args, **kwargs):
    try:
        return 200, fn(*args, **kwargs)
    except service.ServiceError as exc:
        return exc.status, exc.envelope()


def _assert_same(http_result, local_result):
    assert http_result[0] == local_result[0], (
        f"status differs: HTTP {http_result[0]} vs "
        f"local {local_result[0]}"
    )
    assert http_result[1] == local_result[1], (
        "envelope differs between transports"
    )


# --- v1 + rollup-backed LC operations -----------------------------------


def test_ab_health(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/health"),
        _local(local.health),
    )


def test_ab_dyad_status(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"iso1": "USA", "iso2": "IRN"}),
        _local(local.dyad_status, "USA", "IRN"),
    )
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"iso1": "USA", "iso2": "IRN",
                      "as_of": "2026-09-29"}),
        _local(local.dyad_status, "USA", "IRN",
               as_of="2026-09-29"),
    )


def test_ab_dyad_status_not_found(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"iso1": "XXX", "iso2": "YYY"}),
        _local(local.dyad_status, "XXX", "YYY"),
    )


def test_ab_dyad_status_bulk(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"dyads": "USA_IRN,XXX_YYY"}),
        _local(local.dyad_status, dyads="USA_IRN,XXX_YYY"),
    )
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"dyads": "USAIRN"}),
        _local(local.dyad_status, dyads="USAIRN"),
    )


def test_ab_watchlist(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/watchlist"),
        _local(local.watchlist),
    )
    _assert_same(
        _http(client, "GET", "/watchlist",
              params={"labels": "hot"}),
        _local(local.watchlist, labels=["hot"]),
    )
    _assert_same(
        _http(client, "GET", "/watchlist",
              params={"labels": "bogus"}),
        _local(local.watchlist, labels=["bogus"]),
    )


def test_ab_pcs_series(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/pcs-series",
              params={"iso1": "USA", "iso2": "IRN"}),
        _local(local.pcs_series, "USA", "IRN"),
    )
    _assert_same(
        _http(client, "GET", "/pcs-series",
              params={"iso1": "XXX", "iso2": "YYY"}),
        _local(local.pcs_series, "XXX", "YYY"),
    )
    _assert_same(
        _http(client, "GET", "/pcs-series",
              params={"dyads": "USA_IRN,XXX_YYY", "basic": "true"}),
        _local(local.pcs_series, dyads="USA_IRN,XXX_YYY",
               basic=True),
    )


def test_ab_census(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/census"),
        _local(local.census),
    )
    _assert_same(
        _http(client, "GET", "/census-series"),
        _local(local.census_series),
    )


def test_ab_lc_rollup_ops(rollup_env):
    client, local = rollup_env
    for figure, method in (
        ("lc-01", local.lc_01),
        ("lc-02", local.lc_02),
        ("lc-05", local.lc_05),
        ("lc-08", local.lc_08),
        ("lc-09", local.lc_09),
    ):
        _assert_same(
            _http(client, "GET", f"/lc/{figure}",
                  params={"iso1": "USA", "iso2": "IRN"}),
            _local(method, "USA", "IRN"),
        )


def test_ab_version_gate_strict(rollup_env):
    client, local = rollup_env
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"iso1": "USA", "iso2": "IRN",
                      "api_version": "999"}),
        _local(local.dyad_status, "USA", "IRN",
               expected_version="999"),
    )


def test_ab_version_gate_warn(rollup_path, monkeypatch):
    monkeypatch.setenv("ROLLUP_SQLITE", str(rollup_path))
    monkeypatch.setenv("API_VERSION_MODE", "warn")
    client, local = TestClient(create_app()), LocalConnector()
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"iso1": "USA", "iso2": "IRN",
                      "api_version": "999"}),
        _local(local.dyad_status, "USA", "IRN",
               expected_version="999"),
    )


def test_ab_no_rollup_configured(tmp_path, monkeypatch):
    monkeypatch.delenv("ROLLUP_SQLITE", raising=False)
    monkeypatch.delenv("ROLLUP_DUCKDB", raising=False)
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    client, local = TestClient(create_app()), LocalConnector()
    _assert_same(
        _http(client, "GET", "/dyad-status",
              params={"iso1": "USA", "iso2": "IRN"}),
        _local(local.dyad_status, "USA", "IRN"),
    )
    _assert_same(
        _http(client, "GET", "/lc/lc-01",
              params={"iso1": "USA", "iso2": "IRN"}),
        _local(local.lc_01, "USA", "IRN"),
    )


# --- DDA-backed operations ----------------------------------------------


def test_ab_dda_daily_codes_joint(dda_env):
    client, local = dda_env
    for path, method in (
        ("/dev/dda-daily", local.dda_daily),
        ("/dev/dda-codes", local.dda_codes),
        ("/dev/dda-joint", local.dda_joint),
    ):
        _assert_same(
            _http(client, "GET", path,
                  params={"iso1": "AAA", "iso2": "BBB"}),
            _local(method, "AAA", "BBB"),
        )


def test_ab_lc07_and_extents(dda_env):
    client, local = dda_env
    _assert_same(
        _http(client, "GET", "/lc/lc-07",
              params={"iso1": "AAA", "iso2": "BBB"}),
        _local(local.lc_07, "AAA", "BBB"),
    )
    _assert_same(
        _http(client, "GET", "/dev/poc-extent",
              params={"iso1": "AAA", "iso2": "BBB"}),
        _local(local.poc_extent, "AAA", "BBB"),
    )
    _assert_same(
        _http(client, "GET", "/dev/frame-extent"),
        _local(local.frame_extent),
    )


def test_ab_poc_pipeline(dda_env):
    client, local = dda_env
    body = {
        "dyad_id": "AAA_BBB",
        "timeframe": {"start": "2026-09-28", "end": "2026-09-30"},
    }
    _assert_same(
        _http(client, "POST", "/dev/poc-pipeline", json=body),
        _local(local.poc_pipeline, body),
    )
    _assert_same(
        _http(client, "POST", "/dev/poc-pipeline",
              json={"dyad_id": "AAA_BBB"}),
        _local(local.poc_pipeline, {"dyad_id": "AAA_BBB"}),
    )


def test_ab_dda_unconfigured(tmp_path, monkeypatch):
    monkeypatch.delenv("DDA_SQLITE", raising=False)
    monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    monkeypatch.delenv("DDA_SETS_JSON", raising=False)
    monkeypatch.delenv("DDA_SIMPLEXES_JSON", raising=False)
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    client, local = TestClient(create_app()), LocalConnector()
    _assert_same(
        _http(client, "GET", "/dev/dda-daily",
              params={"iso1": "AAA", "iso2": "BBB"}),
        _local(local.dda_daily, "AAA", "BBB"),
    )
