"""Configuration for schwarzschild-backend v1.

Environment variables are read at request time, not import time, so a
test can point the app at a temporary fixture database by monkeypatching
the environment, and so an operator can change the data source without
re-importing the app.

Environment variables (shell, or a local ``.env`` file in the repo
root — see the ``load_dotenv()`` call below; shell wins over ``.env``)
---------------------
ROLLUP_SQLITE
    Full path to a ``rollup_poc_base.sqlite`` file (table
    ``dyad_status_rollup``). If unset, the app still starts and
    ``GET /health`` still returns ok, but the data endpoints return
    503 with a clear message. There is deliberately no hardcoded
    default path: any default that only works on one machine would
    silently serve the wrong database (or none) everywhere else.
    The README shows a placeholder path as an example only.

ROLLUP_DUCKDB
    Optional: full path to a DuckDB conversion of the rollup
    store (built by the data-platform repo's
    ``tools/convert_to_duckdb.py``). When set it wins over
    ROLLUP_SQLITE and the rollup is served by DuckDB (see
    ``app/db.py``); when unset, SQLite serves exactly as before.

PREDICTIVE_SQLITE
    Full path to a ``rollup_predictive.sqlite`` file (the set-share
    predictive build; tables ``dyad_set_predictive`` and
    ``dyad_predictive_summary``). Optional: when set, rollup rows
    are served with the validated two-set exceedance attached
    (``exc45_max`` / ``exc45_max_set``) alongside the legacy
    ``max_exc45`` fields (D11 transition), and /pcs-series also
    carries the build's per-set rows (mu, phi_adopted, bar, exc45
    per as-of for the validated sets) as ``predictive_sets``.
    When unset or missing, rows are served exactly as before,
    with no ``exc45_max`` key and no ``predictive_sets`` key.

PREDICTIVE_DUCKDB
    Optional: full path to a DuckDB conversion of the predictive
    store. When set it wins over PREDICTIVE_SQLITE and the
    predictive store is served by DuckDB (see ``app/db.py``).

API_VERSION_MODE
    ``strict`` (default) or ``warn``. See ``app/versioning.py``.

The payload contract version lives in ``API_VERSION`` below. It
versions the *payload shape*, not code releases: it is bumped only
when a response shape changes in a breaking way (a field removed,
renamed, or retyped). See the README, "Versioning".
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# NOTE(capability): load_dotenv reads a local ``.env`` file (searched
# from the working directory upward, so run uvicorn from the repo
# root) into the process environment, without overriding variables
# already set in the shell — shell values always win over ``.env``.
# This is what lets an operator set ROLLUP_SQLITE once in ``.env``
# instead of prefixing every uvicorn invocation. See ``.env.example``.
load_dotenv()

# NOTE(capability): os.getenv reads one environment variable, returning
# the fallback when it is unset — the standard way to make a service
# configurable without a config file.
API_VERSION = "1"

#: Analyst sets, in the order the rollup stores them. Used to build the
#: per-set blocks in the PCS-series response.
SETS = (
    "escalatory",
    "stability",
    "instability",
    "deescalatory",
    "critical_incidents",
)

#: Rollup columns stored as SQLite INTEGER 0/1 that are booleans in the
#: JSON API. Everything else is returned exactly as stored.
BOOLEAN_COLUMNS = frozenset(
    {
        "flag_insufficient",
        "flag_drifting",
        "flag_hot",
        "flag_atypical",
        "gap_flag",
        "low_volume",
        "stability_stable",
        *(f"above_bar_{s}" for s in SETS),
    }
)

#: Labels in hot-first label-priority order (see README, "Labels").
#: This is the *label assignment* priority: when several flags fire,
#: the label is the first flag in this order. It is also the order
#: the v1 watchlist listing uses as a first pass.
LABEL_PRIORITY = (
    "insufficient",
    "hot",
    "drifting",
    "atypical",
    "steady",
)


def rollup_var() -> str | None:
    """Name of the env var that configured the rollup, or None."""
    if os.getenv("ROLLUP_DUCKDB", "").strip():
        return "ROLLUP_DUCKDB"
    if os.getenv("ROLLUP_SQLITE", "").strip():
        return "ROLLUP_SQLITE"
    return None


def rollup_path() -> Path | None:
    """Return the configured rollup path, or None when unset.

    ROLLUP_DUCKDB wins over ROLLUP_SQLITE when both are set; the
    engine follows the file suffix (see ``app/db.py``).
    """
    raw = os.getenv("ROLLUP_DUCKDB", "").strip() or \
        os.getenv("ROLLUP_SQLITE", "").strip()
    return Path(raw) if raw else None


def predictive_var() -> str | None:
    """Name of the env var that configured the predictive DB."""
    if os.getenv("PREDICTIVE_DUCKDB", "").strip():
        return "PREDICTIVE_DUCKDB"
    if os.getenv("PREDICTIVE_SQLITE", "").strip():
        return "PREDICTIVE_SQLITE"
    return None


def predictive_path() -> Path | None:
    """Return the configured predictive path, or None when unset.

    The predictive DB is the set-share build's output
    (``dyad_predictive_summary`` carries the validated two-set
    exceedance, ``exc45_max`` / ``exc45_max_set``). Unlike the
    rollup it is optional: unset means the exceedance fields are
    simply not attached (see ``app/store.py``). PREDICTIVE_DUCKDB
    wins over PREDICTIVE_SQLITE when both are set.
    """
    raw = os.getenv("PREDICTIVE_DUCKDB", "").strip() or \
        os.getenv("PREDICTIVE_SQLITE", "").strip()
    return Path(raw) if raw else None


# --- DEV ONLY (dev/dda-sidecar branch; not part of the v1 contract) ---
# The DDA sidecar is a second delivery data source: the DDA table
# plus a serving index, built from the mirror by
# tools/build_dda_sidecar.py. Both paths are read at request time,
# like rollup_path above; unset means the dev endpoints 503.

def dda_path() -> Path | None:
    """Return the configured DDA sidecar path, or None when unset.

    DDA *serving* resolves through dda_db() below (the slim
    event store is preferred when configured); this raw path
    remains the sidecar itself. /dev/health resolved through
    dda_db() too since 2026-12-22 (Dan) — the 2026-11-30
    scoping that kept health on the sidecar directly is
    superseded.
    """
    raw = os.getenv("DDA_SQLITE", "").strip()
    return Path(raw) if raw else None


def dda_sets_path() -> Path | None:
    """Return the configured CAMEO-sets JSON path, or None.

    Dev shortcut: the sets live in the analytics repo
    (data-refs/cameo_groups.json). Formalization decides where
    the backend's copy lives; until then the dev endpoints read
    the path from the environment and 503 without it.
    """
    raw = os.getenv("DDA_SETS_JSON", "").strip()
    return Path(raw) if raw else None


def dda_simplexes_path() -> Path | None:
    """Return the configured CAMEO-simplexes JSON path, or None.

    Read as a CODE LIST by the daily/codes dev endpoints (mapped
    set = codes present in the file, verified = soc_long's 318)
    AND for simplex VALUES by /dev/dda-joint (Dan, 2026-10-28 —
    the simplex extension started in dev). The file's source is
    cameo_tokens.json because Dan named it; soc_long as the
    simplex source is still Dan's confirmation to give (tokens
    carries values for 41 codes where soc_long is NULL).
    """
    raw = os.getenv("DDA_SIMPLEXES_JSON", "").strip()
    return Path(raw) if raw else None


def mirror_path() -> Path | None:
    """Return the configured mirror sqlite path, or None.

    DEV ONLY: the choropleth endpoint reads country polygons
    from a gdelt_codes_country table (bounding_box) — the
    slim event store's copy preferred, the mirror's as
    fallback (see geometry_db); the mirror unset on its own
    no longer 503s the endpoint when a slim store is
    configured. The mirror is a third delivery data source
    (after rollup and DDA sidecar). The polygons are
    GDELT's own shapes, so the map join is on GDELT iso
    codes directly — no ISO-numeric mapping.
    """
    raw = os.getenv("MIRROR_SQLITE", "").strip()
    return Path(raw) if raw else None


def event_detail_path() -> Path | None:
    """Return the configured Event Detail slim-store path, or None.

    DEV ONLY (Dan, 2026-11-30): the slim event store
    (event_details.sqlite) built by the data-platform repo's
    event_detail_store_build, invoked from build_sqlite_mirror.py
    (SCHWARZSCHILD_EVENT_DETAIL_SQLITE on that side). When this
    is configured AND the file exists, /dev/event-detail and
    /dev/event-detail/group serve from it; when configured but
    the file is missing, they fall back to the mirror
    (MIRROR_SQLITE) and the payload provenance says so; when
    unset, they serve from the mirror exactly as before.
    """
    raw = os.getenv("EVENT_DETAIL_SQLITE", "").strip()
    return Path(raw) if raw else None


class MirrorShapeError(RuntimeError):
    """MIRROR_SQLITE points at a slim event store (Dan, 2026-12-23).

    The mirror variable names the mirror only: a slim store
    configured there is a misconfiguration, and the resolvers
    below fail loudly (the app maps this to a 503) instead of
    serving the wrong shape under the mirror's name. Point
    EVENT_DETAIL_SQLITE at the slim file instead."""


_shape_cache: dict = {}


def is_slim_store(path: Path) -> bool:
    """True when `path` is an Event Detail slim store: it carries
    the slim tables (_ed_meta, ed_events) and NOT the mirror's
    gdelt_events_core. Cached on (path, mtime, size). A file that
    cannot be opened answers False (the caller's own existence /
    open checks report that failure as before)."""
    try:
        st = path.stat()
    except OSError:
        return False
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _shape_cache:
        return _shape_cache[key]
    result = False
    try:
        from . import db as _db
        con = _db.connect(path)
        try:
            if _db.engine_for(path) == "duckdb":
                rows = con.execute(
                    "SELECT table_name FROM information_schema.tables"
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table'").fetchall()
            tables = {r[0] for r in rows}
            result = ("_ed_meta" in tables and "ed_events" in tables
                      and "gdelt_events_core" not in tables)
        finally:
            con.close()
    except Exception:  # noqa: BLE001 — shape probe only
        result = False
    _shape_cache[key] = result
    return result


def _checked_mirror() -> Path | None:
    """mirror_path() with the slim-shape guard (Dan, 2026-12-23):
    a slim store at MIRROR_SQLITE raises MirrorShapeError."""
    mirror = mirror_path()
    if mirror is not None and mirror.exists() and is_slim_store(mirror):
        raise MirrorShapeError(
            f"MIRROR_SQLITE points at {mirror}, which is an Event "
            "Detail slim store, not a poc_base mirror. Point "
            "EVENT_DETAIL_SQLITE at that file for slim serving and "
            "leave MIRROR_SQLITE on a real mirror (or unset it).")
    return mirror


def dda_db() -> tuple[Path | None, str, bool]:
    """Resolve the database that serves DDA reads (Dan, 2026-11-30).

    Returns (path, source, fell_back). The slim event store
    (EVENT_DETAIL_SQLITE) carries the sidecar's dda table
    verbatim, so when it is configured and the file exists it
    serves DDA reads (source "slim"); otherwise the sidecar
    (DDA_SQLITE, source "sidecar"), with fell_back True when a
    slim store was configured but its file was not found. A
    configured-but-missing slim path is returned as-is when no
    sidecar is configured, so callers' existence checks report
    it as not found; (None, ...) only when no DDA database is
    configured at all.
    """
    slim = event_detail_path()
    if slim is not None and slim.exists():
        return slim, "slim", False
    sidecar = dda_path()
    if sidecar is not None:
        return sidecar, "sidecar", slim is not None
    if slim is not None:
        return slim, "slim", False
    return None, "sidecar", False


def geometry_db() -> tuple[Path | None, str, bool]:
    """Resolve the database that serves country geometry
    (Dan, 2026-12-02).

    Returns (path, source, fell_back), on dda_db()'s
    pattern. The choropleth endpoint's only mirror read
    is the gdelt_codes_country polygons, and the slim
    event store carries that table whole — bounding_box
    in the Postgres array-literal text form
    country_store parses; the slim build names this
    read as one of its purposes — so when the slim
    store (EVENT_DETAIL_SQLITE) is configured and the
    file exists it serves geometry (source "slim");
    otherwise the mirror (MIRROR_SQLITE, source
    "mirror"), with fell_back True when a slim store
    was configured but its file was not found. A
    configured-but-missing slim path is returned as-is
    when no mirror is configured, so callers' existence
    checks report it as not found; (None, ...) only
    when no geometry database is configured at all.
    Content-level fallback (a slim store whose country
    table supplies no polygons) is the caller's, in
    country_store.fetch_country_aggregates.
    """
    slim = event_detail_path()
    if slim is not None and slim.exists():
        return slim, "slim", False
    mirror = _checked_mirror()
    if mirror is not None:
        return mirror, "mirror", slim is not None
    if slim is not None:
        return slim, "slim", False
    return None, "mirror", False


def event_detail_max_events() -> int:
    """Return the EVENT_DETAIL_MAX_EVENTS cap, or 0.

    DEV ONLY (Dan, 2026-11-18): an operator-set ceiling on
    the event rows a single /dev/event-detail or
    /dev/event-detail/group call will process — a safety
    valve for hosts that cannot grind through a heavy
    dyad's 28-day slice (the endpoints aggregate the full
    slice in memory, so an uncapped call on a weak host
    ends in a client timeout with no explanation). When
    the dyad's slice exceeds the cap the store refuses
    with a 503 naming the counts, rather than truncating:
    every figure on the page is an aggregate over the
    full slice, so a partial slice would misstate them
    all. Unset, unparseable or non-positive means no cap
    (the pre-2026-11-18 behaviour); the cap costs one
    count query per call and is only paid when set.
    """
    raw = os.getenv("EVENT_DETAIL_MAX_EVENTS",
                    "").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def version_mode() -> str:
    """Return 'strict' or 'warn', defaulting to strict (fail closed).

    An unrecognised value also falls back to strict rather than
    silently weakening the version check.
    """
    mode = os.getenv("API_VERSION_MODE", "strict").strip().lower()
    return mode if mode in ("strict", "warn") else "strict"
