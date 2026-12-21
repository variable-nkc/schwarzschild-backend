"""Engine-aware read-only connections for the serving stores.

This module is the one seam between the store modules and the two
storage engines the backend can serve from:

* SQLite (the default, and the pipeline's native format), and
* DuckDB (a converted copy of a store, produced by the
  data-platform repo's ``tools/convert_to_duckdb.py``).

The engine is chosen by file suffix: a path ending in ``.duckdb``
is served by DuckDB, anything else by SQLite. ``app/config.py``
resolves the ``ROLLUP_DUCKDB`` / ``PREDICTIVE_DUCKDB`` variables
ahead of the ``*_SQLITE`` ones, so opting a store into DuckDB is
purely a configuration change; every other store (DDA sidecar,
slim event store, mirror) keeps resolving to SQLite paths and is
served exactly as before.

SQLite paths return a plain ``sqlite3`` connection, unchanged.
DuckDB paths return a small wrapper presenting the sqlite3 surface
the store modules actually use:

* ``execute(sql, params)`` with ``?`` placeholders,
* rows supporting name access (``row["col"]``), index access
  (``row[0]``), ``dict(row)``, and iteration,
* ``fetchone`` / ``fetchall`` / direct cursor iteration,
* the connection as a context manager (closes on exit), and
* DuckDB errors translated to ``sqlite3.Error`` so the existing
  ``except sqlite3.Error`` handlers degrade identically.

``duckdb`` is imported lazily, only when a ``.duckdb`` path is
actually opened: a SQLite-only deployment never imports it, and a
``.duckdb`` path configured without the package installed raises a
clear error naming the fix instead of an ImportError traceback.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Union

__all__ = ["Connection", "connect", "engine_for"]


def engine_for(path: Path | str) -> str:
    """Return the engine that serves ``path`` (by file suffix)."""
    return "duckdb" if str(path).endswith(".duckdb") else "sqlite"


class Row:
    """A result row with sqlite3.Row's access patterns.

    Supports ``row["name"]``, ``row[0]``, ``dict(row)``,
    ``row.keys()``, iteration over values, and ``len(row)``.
    """

    __slots__ = ("_cols", "_vals", "_index")

    def __init__(self, cols: tuple[str, ...], vals: tuple):
        self._cols = cols
        self._vals = vals
        self._index = {c: i for i, c in enumerate(cols)}

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._vals[self._index[key]]
        return self._vals[key]

    def keys(self) -> list[str]:
        return list(self._cols)

    def get(self, key: str, default=None):
        i = self._index.get(key)
        return default if i is None else self._vals[i]

    def __iter__(self):
        return iter(self._vals)

    def __len__(self) -> int:
        return len(self._vals)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Row({dict(zip(self._cols, self._vals))!r})"


class _DuckCursor:
    """Presents a DuckDB cursor with the sqlite3 cursor surface.

    Each execute runs on a FRESH DuckDB cursor, never on the
    connection itself: a DuckDB connection holds a single active
    result, so a second execute on it silently replaces the
    result an earlier cursor is still streaming. The store code
    interleaves queries on one connection (the watchlist scan
    looks up each row's label while iterating the scan), which
    sqlite3 tolerates because its cursors are independent;
    per-execute cursors give DuckDB the same semantics.
    """

    def __init__(self, conn: "_DuckConnection", sql: str, params):
        self._conn = conn
        try:
            self._cur = conn._raw.cursor()
            if params:
                self._cur.execute(sql, params)
            else:
                self._cur.execute(sql)
        except Exception as exc:  # translated by the connection
            raise conn._translate(exc) from exc
        desc = self._cur.description or []
        self._cols = tuple(d[0] for d in desc)

    def fetchone(self) -> Row | None:
        try:
            vals = self._cur.fetchone()
        except Exception as exc:
            raise self._conn._translate(exc) from exc
        return None if vals is None else Row(self._cols, tuple(vals))

    def fetchall(self) -> list[Row]:
        try:
            rows = self._cur.fetchall()
        except Exception as exc:
            raise self._conn._translate(exc) from exc
        return [Row(self._cols, tuple(r)) for r in rows]

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row


class _DuckConnection:
    """A read-only DuckDB connection with the sqlite3 surface."""

    #: Engine name, so store code can branch on it via
    #: ``getattr(conn, "engine", "sqlite")`` — a plain
    #: sqlite3 connection carries no such attribute.
    engine = "duckdb"

    def __init__(self, path: Path | str):
        try:
            import duckdb
        except ImportError as exc:
            raise RuntimeError(
                f"store {path} is a DuckDB file but the 'duckdb' "
                "package is not installed; run "
                "`pip install -r requirements.txt` (or unset the "
                "*_DUCKDB path and serve the SQLite store instead)"
            ) from exc
        self._duckdb = duckdb
        self._raw = duckdb.connect(str(path), read_only=True)

    def _translate(self, exc: Exception) -> Exception:
        """Map DuckDB errors onto sqlite3.Error for existing handlers.

        Non-DuckDB exceptions (programming errors in this wrapper)
        pass through untouched so bugs stay visible.
        """
        if isinstance(exc, self._duckdb.Error):
            return sqlite3.DatabaseError(str(exc))
        return exc

    def execute(self, sql: str, params=()) -> _DuckCursor:
        return _DuckCursor(self, sql, params)

    def close(self) -> None:
        self._raw.close()

    def __enter__(self) -> "_DuckConnection":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


#: What connect() returns: a plain sqlite3 connection for SQLite
#: stores, the DuckDB wrapper for .duckdb stores.
Connection = Union[sqlite3.Connection, _DuckConnection]


def connect(path: Path | str) -> Connection:
    """Open ``path`` read-only with the engine its suffix names."""
    if engine_for(path) == "duckdb":
        return _DuckConnection(path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn
