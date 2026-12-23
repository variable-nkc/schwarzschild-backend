"""DuckDB engine tests: the .duckdb serving path must be
payload-identical to SQLite.

Two layers:

* Unit tests for ``app.db`` — the wrapper's row surface, the
  PRAGMA table_info shape the stores rely on, and error
  translation to ``sqlite3.Error``.
* An A/B test: one fixture pair (rollup + predictive) is built
  in SQLite, converted to DuckDB twins, and a battery of
  endpoints is served under both engines; the JSON payloads
  must match exactly (modulo the provenance source label,
  which names the engine by design).

The converter below is a small test-only twin of the
data-platform repo's ``tools/convert_to_duckdb.py`` — same type
mapping (TEXT->VARCHAR, REAL->DOUBLE, INTEGER->BIGINT), no
verification machinery.
"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db
from v2_fixture import convert_db
from app.main import create_app

duckdb = pytest.importorskip("duckdb")

SETS = (
    "escalatory",
    "stability",
    "instability",
    "deescalatory",
    "critical_incidents",
)

COLUMNS = [
    "iso1", "iso2", "as_of", "temperature", "label",
    "flag_insufficient", "flag_drifting", "flag_hot",
    "flag_atypical", "v_7d", "v_28d", "days_present_7",
    "max_exc45", "max_exc45_set", "anomaly_composite",
    "anomaly_composite_raw", "anomaly_max3d", "gap_flag",
    "insufficient_sets", "low_volume", "config_profile",
    "vintage", "computed_at", "build_id", "fingerprint",
]
for _set in SETS:
    COLUMNS += [
        f"share_r7_{_set}", f"dir_r7_{_set}", f"std_r7_{_set}",
        f"above_bar_{_set}", f"dir_r28_{_set}", f"std_r28_{_set}",
    ]

REAL_COLUMNS = {
    "temperature", "v_7d", "v_28d", "days_present_7", "max_exc45",
    "anomaly_composite", "anomaly_composite_raw", "anomaly_max3d",
} | {
    f"{p}_{s}" for s in SETS for p in ("share_r7", "std_r7", "std_r28")
}
INT_COLUMNS = {
    "flag_insufficient", "flag_drifting", "flag_hot",
    "flag_atypical", "gap_flag", "low_volume", "vintage",
} | {f"above_bar_{s}" for s in SETS}


def _col_type(name: str) -> str:
    if name in REAL_COLUMNS:
        return "REAL"
    if name in INT_COLUMNS:
        return "INTEGER"
    return "TEXT"


def _row(iso1, iso2, as_of, label, temperature, flags):
    row = {c: None for c in COLUMNS}
    row.update({
        "iso1": iso1, "iso2": iso2, "as_of": as_of,
        "temperature": temperature, "label": label,
        "max_exc45": 0.8, "max_exc45_set": "critical_incidents",
        "anomaly_composite": 1.5, "anomaly_composite_raw": 1.2,
        "anomaly_max3d": 2.0,
        "flag_insufficient": 1 if "insufficient" in flags else 0,
        "flag_drifting": 1 if "drifting" in flags else 0,
        "flag_hot": 1 if "hot" in flags else 0,
        "flag_atypical": 1 if "atypical" in flags else 0,
        "v_7d": 500.0, "v_28d": 2000.0, "days_present_7": 7.0,
        "gap_flag": 0, "insufficient_sets": "", "low_volume": 0,
        "config_profile": "default", "vintage": 366,
        "computed_at": "2026-10-26T20:50:40+00:00",
        "build_id": "f5b7de9", "fingerprint": "test-fingerprint",
    })
    for name in SETS:
        row[f"share_r7_{name}"] = 0.1
        row[f"dir_r7_{name}"] = "steady"
        row[f"std_r7_{name}"] = 0.5
        row[f"above_bar_{name}"] = 0
        row[f"dir_r28_{name}"] = "steady"
        row[f"std_r28_{name}"] = 0.5
    row["dir_r7_escalatory"] = "up"
    row["share_r7_escalatory"] = 0.3
    row["std_r7_escalatory"] = 2.5
    return row


def _build_rollup(path: Path) -> Path:
    conn = sqlite3.connect(path)
    cols_sql = ", ".join(f'"{c}" {_col_type(c)}' for c in COLUMNS)
    conn.execute(f"CREATE TABLE dyad_status_rollup ({cols_sql})")
    rows = [
        _row("USA", "GBR", "2026-09-30", "steady", 0.1, ()),
        _row("USA", "FRA", "2026-09-30", "atypical", 0.2, ("atypical",)),
        _row("USA", "CAN", "2026-09-30", "drifting", 0.3, ("drifting",)),
        _row("USA", "IRN", "2026-09-30", "hot", 0.6, ("hot",)),
        _row("USA", "MEX", "2026-09-30", "insufficient", 0.0,
             ("insufficient",)),
        _row("USA", "IRN", "2026-09-29", "drifting", 0.4, ("drifting",)),
        _row("USA", "IRN", "2026-09-28", "steady", 0.35, ()),
    ]
    ph = ", ".join("?" * len(COLUMNS))
    for row in rows:
        conn.execute(
            f"INSERT INTO dyad_status_rollup ({', '.join(COLUMNS)}) "
            f"VALUES ({ph})", [row[c] for c in COLUMNS])
    # Real rollups carry this index and LC-09's peer queries
    # name it in their INDEXED BY hint; without it the SQLite
    # run 503s where DuckDB (no hints) serves fine.
    conn.execute(
        "CREATE INDEX idx_rollup_dyad "
        "ON dyad_status_rollup (iso1, iso2, as_of)")
    conn.commit()
    conn.close()
    return path


def _build_predictive(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE dyad_predictive_summary "
        "(iso1 TEXT, iso2 TEXT, as_of TEXT, exc45_max REAL, "
        "exc45_max_set TEXT)")
    conn.execute(
        'CREATE TABLE dyad_set_predictive '
        '(iso1 TEXT, iso2 TEXT, as_of TEXT, "set" TEXT, mu REAL, '
        "phi_current REAL, phi_adopted REAL, k REAL, bar REAL, "
        "exc45 REAL, vintage INTEGER, validated INTEGER)")
    for as_of in ("2026-09-28", "2026-09-29", "2026-09-30"):
        conn.execute(
            "INSERT INTO dyad_predictive_summary VALUES "
            "('USA', 'IRN', ?, 0.9984, 'escalatory')", (as_of,))
        for set_name, mu in (("escalatory", 0.5595),
                             ("instability", 0.2642)):
            conn.execute(
                "INSERT INTO dyad_set_predictive VALUES "
                "('USA', 'IRN', ?, ?, ?, 12.956, 12.956, 5.1245, "
                "0.1868, 0.9984, 380, 1)", (as_of, set_name, mu))
    conn.commit()
    conn.close()
    return path


_TYPE_MAP = {"REAL": "DOUBLE", "INTEGER": "BIGINT", "TEXT": "VARCHAR",
             "": "VARCHAR"}


def _to_duckdb(src: Path, dst: Path) -> Path:
    """Convert a SQLite fixture to its DuckDB twin (test-only)."""
    sq = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dk = duckdb.connect(str(dst))
    tables = [r[0] for r in sq.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        info = sq.execute(f"PRAGMA table_info({table})").fetchall()
        cols = ", ".join(
            f'"{r[1]}" {_TYPE_MAP.get((r[2] or "").upper(), "VARCHAR")}'
            for r in info)
        dk.execute(f'CREATE TABLE "{table}" ({cols})')
        rows = sq.execute(f'SELECT * FROM "{table}"').fetchall()
        if rows:
            ph = ", ".join("?" * len(info))
            dk.executemany(f'INSERT INTO "{table}" VALUES ({ph})', rows)
    dk.close()
    sq.close()
    return dst


@pytest.fixture()
def stores(tmp_path: Path):
    rollup_sq = _build_rollup(tmp_path / "rollup_poc_base.sqlite")
    pred_sq = _build_predictive(tmp_path / "rollup_predictive.sqlite")
    convert_db(rollup_sq)
    convert_db(pred_sq)
    rollup_dk = _to_duckdb(rollup_sq, tmp_path / "rollup_poc_base.duckdb")
    pred_dk = _to_duckdb(pred_sq, tmp_path / "rollup_predictive.duckdb")
    return (rollup_sq, pred_sq), (rollup_dk, pred_dk)


# ---------------- app.db unit tests ----------------

def test_engine_for_suffix() -> None:
    assert db.engine_for(Path("x.duckdb")) == "duckdb"
    assert db.engine_for(Path("x.sqlite")) == "sqlite"
    assert db.engine_for("no_suffix") == "sqlite"


def test_duckdb_row_surface(stores) -> None:
    (_sq, _psq), (rollup_dk, _pdk) = stores
    with db.connect(rollup_dk) as conn:
        row = conn.execute(
            "SELECT iso1, temperature FROM dyad_status_rollup "
            "WHERE iso2 = ? AND as_of = ?",
            ("IRN", 2461313)).fetchone()
        assert row["iso1"] == "USA"
        assert row[1] == 0.6
        assert dict(row) == {"iso1": "USA", "temperature": 0.6}
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(dyad_status_rollup)")}
        assert {"iso1", "temperature", "label_id"} <= cols
        rows = conn.execute(
            "SELECT as_of FROM dyad_status_rollup "
            "WHERE iso1 = 'USA' AND iso2 = 'IRN' ORDER BY as_of"
        ).fetchall()
        assert [r[0] for r in rows] == [2461311, 2461312, 2461313]
        # Direct cursor iteration, as anchors.py uses it.
        seen = [r[0] for r in conn.execute(
            "SELECT DISTINCT label FROM ref_label")]
        assert "hot" in seen


def test_duckdb_error_translates_to_sqlite_error(stores) -> None:
    (_sq, _psq), (rollup_dk, _pdk) = stores
    with db.connect(rollup_dk) as conn:
        with pytest.raises(sqlite3.Error):
            conn.execute("SELECT * FROM no_such_table").fetchall()


def test_config_duckdb_vars_win(monkeypatch: pytest.MonkeyPatch,
                                 tmp_path: Path) -> None:
    monkeypatch.setenv("ROLLUP_SQLITE", str(tmp_path / "r.sqlite"))
    monkeypatch.setenv("PREDICTIVE_SQLITE", str(tmp_path / "p.sqlite"))
    assert config.rollup_path() == tmp_path / "r.sqlite"
    assert config.rollup_var() == "ROLLUP_SQLITE"
    monkeypatch.setenv("ROLLUP_DUCKDB", str(tmp_path / "r.duckdb"))
    monkeypatch.setenv("PREDICTIVE_DUCKDB", str(tmp_path / "p.duckdb"))
    assert config.rollup_path() == tmp_path / "r.duckdb"
    assert config.predictive_path() == tmp_path / "p.duckdb"
    assert config.rollup_var() == "ROLLUP_DUCKDB"
    assert config.predictive_var() == "PREDICTIVE_DUCKDB"


# ---------------- A/B payload equality ----------------

_CALLS = [
    ("GET", "/health", None),
    ("GET", "/dyad-status",
     {"iso1": "USA", "iso2": "IRN", "as_of": "2026-09-30"}),
    ("GET", "/dyad-status",
     {"iso1": "USA", "iso2": "XXX", "as_of": "2026-09-30"}),
    ("GET", "/watchlist", {"as_of": "2026-09-30"}),
    ("GET", "/pcs-series", {"iso1": "USA", "iso2": "IRN"}),
    ("GET", "/pcs-series",
     {"dyads": "USA_IRN,USA_GBR", "basic": "1"}),
    ("GET", "/census", {"as_of": "2026-09-30"}),
    ("GET", "/census-series", None),
    # The rollup-backed /lc/ endpoints (LC-09 regression,
    # 2026-12-21: fetch_lc09's INDEXED BY hint and
    # date(?, '-45 days') were SQLite-only and made LC-09
    # the one page that failed against the DuckDB stores;
    # the rest of the LC family rides along so the whole
    # class stays covered).
    ("GET", "/lc/lc-01",
     {"iso1": "USA", "iso2": "IRN", "as_of": "2026-09-30"}),
    ("GET", "/lc/lc-02",
     {"iso1": "USA", "iso2": "IRN", "as_of": "2026-09-30"}),
    ("GET", "/lc/lc-05",
     {"iso1": "USA", "iso2": "IRN", "as_of": "2026-09-30"}),
    ("GET", "/lc/lc-08",
     {"iso1": "USA", "iso2": "IRN", "as_of": "2026-09-30"}),
    ("GET", "/lc/lc-09",
     {"iso1": "USA", "iso2": "IRN", "as_of": "2026-09-30"}),
]


def _normalized(body):
    """Replace the engine-naming provenance label for comparison."""
    if isinstance(body, dict):
        prov = body.get("provenance")
        if isinstance(prov, dict) and "source" in prov:
            prov = dict(prov)
            prov["source"] = "<engine>"
            body = {**body, "provenance": prov}
    return body


def test_payloads_identical_across_engines(
        stores, monkeypatch: pytest.MonkeyPatch) -> None:
    (rollup_sq, pred_sq), (rollup_dk, pred_dk) = stores
    monkeypatch.setenv("API_VERSION_MODE", "strict")
    monkeypatch.delenv("DDA_SQLITE", raising=False)
    monkeypatch.delenv("DDA_SETS_JSON", raising=False)
    monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    monkeypatch.delenv("MIRROR_SQLITE", raising=False)

    def run(rollup_var: str, rollup: Path,
            pred_var: str, pred: Path):
        monkeypatch.delenv("ROLLUP_SQLITE", raising=False)
        monkeypatch.delenv("ROLLUP_DUCKDB", raising=False)
        monkeypatch.delenv("PREDICTIVE_SQLITE", raising=False)
        monkeypatch.delenv("PREDICTIVE_DUCKDB", raising=False)
        monkeypatch.setenv(rollup_var, str(rollup))
        monkeypatch.setenv(pred_var, str(pred))
        client = TestClient(create_app())
        out = []
        for _method, path, params in _CALLS:
            resp = client.get(path, params=params)
            out.append((resp.status_code, _normalized(resp.json())))
        return out

    sqlite_out = run("ROLLUP_SQLITE", rollup_sq,
                     "PREDICTIVE_SQLITE", pred_sq)
    duck_out = run("ROLLUP_DUCKDB", rollup_dk,
                   "PREDICTIVE_DUCKDB", pred_dk)
    for call, s, d in zip(_CALLS, sqlite_out, duck_out):
        assert s == d, f"payload mismatch on {call}: {s} != {d}"
    # And the DuckDB run really did serve data (not empty 503s).
    # _CALLS order: health, dyad-status, dyad-status(unknown),
    # watchlist, pcs-series, pcs-series bulk, census, census-series,
    # lc-01, lc-02, lc-05, lc-08, lc-09.
    assert duck_out[1][0] == 200
    assert duck_out[3][0] == 200
    assert duck_out[4][0] == 200
    assert duck_out[12][0] == 200
    assert duck_out[12][1]["data"]["peers"], \
        "lc-09 under DuckDB returned no peers"


# ---------------- /dev/health across source sets ----------------
# Health resolves three sources (rollup, DDA, events) and,
# since 2026-12-22, follows the served-source resolvers:
# DDA and events may each come from the slim event store
# instead of the sidecar / mirror. Every store may be
# SQLite or DuckDB by file suffix, in any combination.
# Fixtures carry test_health.py's calendar and dyads (the
# slim file holds the same data: dda verbatim, ed_events
# Julian-encoded; the mirror's null-country row becomes a
# second domestic row, as in test_health's slim fixture).

_HEALTH_DYADS = [
    ("A", "B", 100, "hot"),
    ("C", "D", 50, "steady"),
    ("E", "F", 30, "drifting"),
    ("G", "H", 0, "insufficient"),
    ("K", "L", 10, "insufficient"),
    ("I", "J", 0, "insufficient"),
]


def _health_days():
    from datetime import date, timedelta
    day = date(2026, 9, 2)
    while day <= date(2026, 9, 30):
        yield day
        day += timedelta(days=1)


def _build_health_stores(tmp_path: Path) -> dict:
    from datetime import date
    rollup = tmp_path / "rollup.sqlite"
    con = sqlite3.connect(rollup)
    con.execute(
        "CREATE TABLE dyad_status_rollup (iso1 TEXT, iso2 TEXT,"
        " as_of TEXT, v_7d REAL, temperature REAL, label TEXT,"
        " vintage INTEGER, build_id TEXT)")
    for day in _health_days():
        for iso1, iso2, v_7d, label in _HEALTH_DYADS:
            lab = label
            if (iso1, iso2) == ("I", "J") \
                    and day == date(2026, 9, 29):
                lab = "atypical"
            con.execute(
                "INSERT INTO dyad_status_rollup VALUES (?, ?, ?,"
                " ?, 0.5, ?, 366, 'test-build')",
                (iso1, iso2, day.isoformat(), v_7d, lab))
    con.commit()
    con.close()

    dda = tmp_path / "dda.sqlite"
    con = sqlite3.connect(dda)
    con.execute(
        "CREATE TABLE dda (iso1 TEXT, iso2 TEXT, obs_date TEXT,"
        " cameo_code TEXT, obs_count INTEGER)")
    for day in _health_days():
        if day == date(2026, 9, 27):
            continue
        for iso1, iso2 in (("A", "B"), ("C", "D"), ("E", "F")):
            con.execute(
                "INSERT INTO dda VALUES (?, ?, ?, '001', 1)",
                (iso1, iso2, day.isoformat()))
    con.commit()
    con.close()

    mirror = tmp_path / "mirror.sqlite"
    con = sqlite3.connect(mirror)
    con.execute(
        "CREATE TABLE gdelt_events_core (event_date TEXT,"
        " actor1_country_code TEXT, actor2_country_code TEXT,"
        " is_root_event INTEGER)")
    for day in _health_days():
        if day == date(2026, 9, 27):
            continue
        for a1, a2 in (("A", "B"), ("C", "D"), ("E", "F")):
            con.execute(
                "INSERT INTO gdelt_events_core VALUES"
                " (?, ?, ?, 1)", (day.isoformat(), a1, a2))
        con.execute(
            "INSERT INTO gdelt_events_core VALUES (?, 'X', 'X', 1)",
            (day.isoformat(),))
        con.execute(
            "INSERT INTO gdelt_events_core VALUES"
            " (?, NULL, 'B', 0)", (day.isoformat(),))
    con.commit()
    con.close()

    slim = tmp_path / "slim.sqlite"
    con = sqlite3.connect(slim)
    con.execute(
        "CREATE TABLE dda (id INTEGER, iso1 TEXT, iso2 TEXT,"
        " obs_date TEXT, cameo_code TEXT, obs_count INTEGER)")
    con.execute(
        "CREATE TABLE ed_events (d INTEGER, iso1 TEXT,"
        " iso2 TEXT, cameo TEXT, geo_id INTEGER, a1 INTEGER,"
        " a2 INTEGER, sources INTEGER, articles INTEGER,"
        " mentions INTEGER, tone REAL, domain_id INTEGER)")
    row_id = 0
    for day in _health_days():
        if day == date(2026, 9, 27):
            continue
        for iso1, iso2 in (("A", "B"), ("C", "D"), ("E", "F")):
            row_id += 1
            con.execute(
                "INSERT INTO dda VALUES (?, ?, ?, ?, '001', 1)",
                (row_id, iso1, iso2, day.isoformat()))
        jd = day.toordinal() + 1721424
        for a1, a2 in (("A", "B"), ("C", "D"), ("E", "F"),
                       ("X", "X"), ("Y", "Y")):
            con.execute(
                "INSERT INTO ed_events VALUES (?, ?, ?, '001',"
                " NULL, NULL, NULL, 1, 1, 1, 0.0, NULL)",
                (jd, a1, a2))
    con.commit()
    con.close()

    convert_db(rollup)
    out = {}
    for name, path in (("rollup", rollup), ("dda", dda),
                       ("mirror", mirror), ("slim", slim)):
        twin = _to_duckdb(path, tmp_path / f"{name}.duckdb")
        out[name] = (path, twin)
    return out


_HEALTH_VARS = ("ROLLUP_SQLITE", "ROLLUP_DUCKDB",
                "PREDICTIVE_SQLITE", "PREDICTIVE_DUCKDB",
                "DDA_SQLITE", "MIRROR_SQLITE",
                "EVENT_DETAIL_SQLITE")


def test_health_payloads_across_engines_and_sources(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stores = _build_health_stores(tmp_path)
    monkeypatch.setenv("API_VERSION_MODE", "strict")

    def run(env: dict) -> dict:
        for var in _HEALTH_VARS:
            monkeypatch.delenv(var, raising=False)
        for var, path in env.items():
            monkeypatch.setenv(var, str(path))
        client = TestClient(create_app())
        resp = client.get("/dev/health", params={
            "as_of": "2026-09-30", "api_version": "1"})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]

    rq, dq = stores["rollup"]
    rd, dd = stores["dda"]
    rm, dm = stores["mirror"]
    rs, ds = stores["slim"]

    classic_sqlite = run({"ROLLUP_SQLITE": rq, "DDA_SQLITE": rd,
                          "MIRROR_SQLITE": rm})
    classic_duckdb = run({"ROLLUP_DUCKDB": dq, "DDA_SQLITE": dd,
                          "MIRROR_SQLITE": dm})
    assert classic_duckdb == classic_sqlite

    mixed = run({"ROLLUP_DUCKDB": dq, "DDA_SQLITE": rd,
                 "MIRROR_SQLITE": dm})
    assert mixed == classic_sqlite

    slim_sqlite = run({"ROLLUP_SQLITE": rq,
                       "EVENT_DETAIL_SQLITE": rs})
    slim_duckdb = run({"ROLLUP_DUCKDB": dq,
                       "EVENT_DETAIL_SQLITE": ds})
    assert slim_duckdb == slim_sqlite

    # Same underlying data, so the slim-served payload equals
    # the classic one apart from the provenance source labels.
    def _sources_blank(data):
        data = {**data,
                "provenance": {**data["provenance"],
                               "dda_source": None,
                               "events_source": None}}
        return data

    assert _sources_blank(slim_sqlite) == _sources_blank(
        classic_sqlite)
    assert slim_sqlite["provenance"]["dda_source"] == "slim"
    assert slim_sqlite["provenance"]["events_source"] == "slim"
    assert classic_sqlite["provenance"]["dda_source"] == "sidecar"
    assert classic_sqlite["provenance"]["events_source"] == "mirror"
