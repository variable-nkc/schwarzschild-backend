"""Convert a v1-shaped fixture store to format v2, in place.

The test fixtures were written against the v1 on-disk shape
(text labels, ISO as_of, per-row build stamps). The backend now
serves format v2 only (app.store_format), so each fixture builder
calls convert_db(path) once its v1 file is written; the file is
rewritten in the v2 shape the producers emit (ids + Julian
as_of + in-file reference tables + store_meta), and the tests
then exercise the real v2 read path.

The id assignments are the producers' canonical ones
(seqbayes.storefmt): sets in SET_ORDER, directions and labels
alphabetical, insufficient_sets as the SET_ORDER bitmask,
grades indicative/validated. Only columns a fixture actually
carries are converted — variant fixtures (no cooling flags, no
grade, partial stamp columns) keep their shape.
"""

from __future__ import annotations

import datetime as _dt
import re
import sqlite3
from pathlib import Path

SET_ORDER = ["escalatory", "stability", "instability",
             "deescalatory", "critical_incidents"]
SET_IDS = {n: i + 1 for i, n in enumerate(SET_ORDER)}
DIRECTION_IDS = {n: i + 1 for i, n in enumerate(
    ["down", "insufficient", "steady", "up"])}
LABEL_IDS = {n: i + 1 for i, n in enumerate(
    ["atypical", "drifting", "hot", "insufficient", "steady"])}
GRADE_IDS = {n: i + 1 for i, n in enumerate(
    ["indicative", "validated"])}
_STAMPS = ("computed_at", "config_profile", "build_id")


def _jd(iso: str) -> int:
    return _dt.date.fromisoformat(str(iso)[:10]).toordinal() + 1721424


def _insufficient_id(csv) -> int:
    if not csv:
        return 0
    mask = 0
    for name in str(csv).split(","):
        mask |= 1 << SET_ORDER.index(name.strip())
    return mask


def _insufficient_csv(mask: int) -> str:
    return ",".join(n for i, n in enumerate(SET_ORDER)
                    if mask & (1 << i))


def _tables(con) -> set:
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _cols(con, table: str) -> list:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def _meta(con) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS store_meta "
                "(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT OR REPLACE INTO store_meta VALUES "
                "('format_version', '2')")


def _rewrite(con, table: str, rows: list, colmap: dict,
             types: dict) -> None:
    """Replace `table` with its v2 shape. colmap: v1 name ->
    (v2 name, encode fn or None); columns absent from colmap
    pass through unchanged (keeping their declared type);
    columns mapped to None are dropped (their values are
    handled by the caller, e.g. stamps)."""
    idx_sql = [r[0] for r in con.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' "
        "AND tbl_name = ? AND sql IS NOT NULL", (table,))]
    info = con.execute(f"PRAGMA table_info({table})").fetchall()
    old_cols = [r[1] for r in info]
    old_types = {r[1]: (r[2] or "TEXT") for r in info}
    new_cols = []
    for c in old_cols:
        if c in colmap:
            if colmap[c] is not None:
                new_cols.append(colmap[c][0])
        else:
            new_cols.append(c)
    decl = ", ".join(
        f'"{c}" {types.get(c, old_types.get(c, "TEXT"))}'
        for c in new_cols)
    con.execute(f'DROP TABLE "{table}"')
    con.execute(f'CREATE TABLE "{table}" ({decl})')
    if rows:
        out_rows = []
        for row in rows:
            out = []
            for c in old_cols:
                if c in colmap:
                    if colmap[c] is None:
                        continue
                    fn = colmap[c][1]
                    out.append(fn(row[c]) if fn else row[c])
                else:
                    out.append(row[c])
            out_rows.append(out)
        ph = ", ".join("?" * len(new_cols))
        con.executemany(
            f'INSERT INTO "{table}" VALUES ({ph})', out_rows)
    for sql in idx_sql:
        con.execute(_translate_index(sql, colmap))


def _translate_index(sql: str, colmap: dict) -> str:
    out = sql
    for v1, mapped in colmap.items():
        if mapped is None:
            continue
        v2 = mapped[0]
        out = re.sub(rf'(?<![\w"])"?{re.escape(v1)}"?(?![\w])',
                     v2, out)
    return out


def convert_rollup_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        if "dyad_status_rollup" not in _tables(con):
            return
        cols = _cols(con, "dyad_status_rollup")
        if "label" not in cols:
            return  # already v2
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM dyad_status_rollup")]
        # Build stamp: one row from the fixture's uniform stamps.
        stamp_vals = {}
        for c in _STAMPS:
            if c in cols:
                vals = {r[c] for r in rows}
                stamp_vals[c] = vals.pop() if len(vals) == 1 \
                    else None
        con.execute("CREATE TABLE ref_set (id INTEGER PRIMARY KEY, "
                    "name TEXT NOT NULL)")
        con.executemany("INSERT INTO ref_set VALUES (?, ?)",
                        [(i, n) for n, i in SET_IDS.items()])
        con.execute("CREATE TABLE ref_direction (id INTEGER "
                    "PRIMARY KEY, label TEXT NOT NULL)")
        con.executemany("INSERT INTO ref_direction VALUES (?, ?)",
                        [(i, n) for n, i in DIRECTION_IDS.items()])
        con.execute("CREATE TABLE ref_label (id INTEGER PRIMARY "
                    "KEY, label TEXT NOT NULL)")
        con.executemany("INSERT INTO ref_label VALUES (?, ?)",
                        [(i, n) for n, i in LABEL_IDS.items()])
        con.execute("CREATE TABLE ref_insufficient_sets (id INTEGER "
                    "PRIMARY KEY, sets_csv TEXT NOT NULL)")
        con.executemany("INSERT INTO ref_insufficient_sets "
                        "VALUES (?, ?)",
                        [(m, _insufficient_csv(m)) for m in range(32)])
        con.execute("CREATE TABLE ref_build_stamp (id INTEGER "
                    "PRIMARY KEY, computed_at TEXT, "
                    "config_profile TEXT, build_id TEXT)")
        stamp_id = None
        if stamp_vals:
            cur = con.execute(
                "INSERT INTO ref_build_stamp (computed_at, "
                "config_profile, build_id) VALUES (?, ?, ?)",
                (stamp_vals.get("computed_at"),
                 stamp_vals.get("config_profile"),
                 stamp_vals.get("build_id")))
            stamp_id = cur.lastrowid
        colmap = {
            "as_of": ("as_of", _jd),
            "label": ("label_id",
                      lambda v: LABEL_IDS[v] if v is not None
                      else None),
            "dir_summary_set": ("dir_summary_set_id",
                                lambda v: SET_IDS[v]
                                if v is not None else None),
            "dir_summary_direction": (
                "dir_summary_direction_id",
                lambda v: DIRECTION_IDS[v] if v is not None
                else None),
            "max_exc45_set": ("max_exc45_set_id",
                              lambda v: SET_IDS[v]
                              if v is not None else None),
            "insufficient_sets": ("insufficient_sets_id",
                                  _insufficient_id),
        }
        for s in SET_ORDER:
            for w in ("r7", "r28"):
                c = f"dir_{w}_{s}"
                if c in cols:
                    colmap[c] = (c + "_id",
                                 lambda v: DIRECTION_IDS[v]
                                 if v is not None else None)
        for c in _STAMPS:
            if c in cols:
                colmap[c] = None
        types = {c: "INTEGER" for c in
                 ["as_of", "label_id", "dir_summary_set_id",
                  "dir_summary_direction_id", "max_exc45_set_id",
                  "insufficient_sets_id", "build_stamp_id"]}
        for c in list(colmap):
            if colmap[c] is not None:
                types[colmap[c][0]] = "INTEGER"
        _rewrite(con, "dyad_status_rollup", rows, colmap, types)
        if "build_stamp_id" not in _cols(con, "dyad_status_rollup"):
            con.execute("ALTER TABLE dyad_status_rollup "
                        "ADD COLUMN build_stamp_id INTEGER")
        if stamp_id is not None:
            con.execute(
                "UPDATE dyad_status_rollup SET build_stamp_id = ?",
                (stamp_id,))
        _meta(con)
        con.commit()
    finally:
        con.close()


def convert_predictive_db(path: Path) -> None:
    con = sqlite3.connect(path)
    try:
        tables = _tables(con)
        if "dyad_set_predictive" not in tables:
            # Summary-only fixture: still needs the format's
            # reference tables + meta for the backend's gate.
            if "dyad_predictive_summary" in tables and \
                    "exc45_max_set" in _cols(
                        con, "dyad_predictive_summary"):
                con.execute(
                    "CREATE TABLE ref_set (id INTEGER PRIMARY KEY, "
                    "name TEXT NOT NULL, k REAL, bar REAL)")
                con.executemany(
                    "INSERT INTO ref_set VALUES (?, ?, NULL, NULL)",
                    [(i, n) for n, i in SET_IDS.items()])
                con.execute(
                    "CREATE TABLE ref_grade (id INTEGER PRIMARY "
                    "KEY, label TEXT NOT NULL)")
                con.executemany(
                    "INSERT INTO ref_grade VALUES (?, ?)",
                    [(i, n) for n, i in GRADE_IDS.items()])
                con.row_factory = sqlite3.Row
                srows = [dict(r) for r in con.execute(
                    "SELECT * FROM dyad_predictive_summary")]
                _rewrite(con, "dyad_predictive_summary", srows,
                         {"as_of": ("as_of", _jd),
                          "exc45_max_set": (
                              "exc45_max_set_id",
                              lambda v: SET_IDS[v]
                              if v is not None else None)},
                         {"as_of": "INTEGER",
                          "exc45_max_set_id": "INTEGER"})
                _meta(con)
                con.commit()
            return
        cols = _cols(con, "dyad_set_predictive")
        if "set" not in cols:
            return  # already v2
        con.row_factory = sqlite3.Row
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM dyad_set_predictive")]
        # ref_set carries the fixture's per-set k/bar (from the
        # rows, asserted constant per set when present).
        kb = {}
        for name in SET_ORDER:
            ks = {r["k"] for r in rows
                  if r["set"] == name and "k" in cols}
            bs = {r["bar"] for r in rows
                  if r["set"] == name and "bar" in cols}
            kb[name] = (ks.pop() if len(ks) == 1 else None,
                        bs.pop() if len(bs) == 1 else None)
        con.execute("CREATE TABLE ref_set (id INTEGER PRIMARY KEY, "
                    "name TEXT NOT NULL, k REAL, bar REAL)")
        con.executemany(
            "INSERT INTO ref_set VALUES (?, ?, ?, ?)",
            [(SET_IDS[n], n, kb[n][0], kb[n][1])
             for n in SET_ORDER])
        con.execute("CREATE TABLE ref_grade (id INTEGER PRIMARY "
                    "KEY, label TEXT NOT NULL)")
        con.executemany("INSERT INTO ref_grade VALUES (?, ?)",
                        [(i, n) for n, i in GRADE_IDS.items()])
        colmap = {
            "as_of": ("as_of", _jd),
            "set": ("set_id",
                    lambda v: SET_IDS[v] if v is not None else None),
        }
        if "k" in cols:
            colmap["k"] = None
        if "bar" in cols:
            colmap["bar"] = None
        if "grade" in cols:
            colmap["grade"] = ("grade_id",
                               lambda v: GRADE_IDS[v]
                               if v is not None else None)
        types = {"as_of": "INTEGER", "set_id": "INTEGER",
                 "grade_id": "INTEGER"}
        _rewrite(con, "dyad_set_predictive", rows, colmap, types)
        if "validated" not in cols:
            # Pre-D16 fixture shape: validated is part of the
            # v2 schema; the v1 backend derived it from the set
            # name (the validated pair is escalatory +
            # instability in every generation), so fill it
            # with that same derivation.
            con.execute("ALTER TABLE dyad_set_predictive "
                        "ADD COLUMN validated INTEGER")
            con.execute(
                "UPDATE dyad_set_predictive SET validated = "
                "CASE WHEN set_id IN (1, 3) THEN 1 ELSE 0 END")
        if "grade" not in cols:
            # Pre-D19 fixture shape: grade_id joins the v2
            # schema as NULL (the producer's grade comes from
            # the phi fallback mask, which a fixture cannot
            # reconstruct; the backend omits the grade key
            # for NULL, preserving the v1 key-absence
            # contract for pre-D19 files).
            con.execute("ALTER TABLE dyad_set_predictive "
                        "ADD COLUMN grade_id INTEGER")
        if "dyad_predictive_summary" in tables:
            scols = _cols(con, "dyad_predictive_summary")
            if "exc45_max_set" in scols:
                srows = [dict(r) for r in con.execute(
                    "SELECT * FROM dyad_predictive_summary")]
                smap = {
                    "as_of": ("as_of", _jd),
                    "exc45_max_set": (
                        "exc45_max_set_id",
                        lambda v: SET_IDS[v] if v is not None
                        else None),
                }
                _rewrite(con, "dyad_predictive_summary", srows,
                         smap, {"as_of": "INTEGER",
                                "exc45_max_set_id": "INTEGER"})
        _meta(con)
        con.commit()
    finally:
        con.close()


def convert_db(path: Path) -> None:
    """Convert whichever of the rollup / predictive stores the
    file at `path` holds (a fixture file may hold both)."""
    convert_rollup_db(path)
    convert_predictive_db(path)
