"""Transport-neutral service layer for the schwarzschild backend.

Every operation the backend serves lives here exactly once, as a
plain function: inputs in (already-parsed Python values), the
response envelope out (a plain dict with the ``ApiResponse`` shape —
``api_version``, ``provenance``, ``warnings``, ``data``, ``error``).
Failures raise :class:`ServiceError`, which carries the HTTP status
the hosted transport maps it to plus the ``code``/``message`` the
error envelope carries today.

Two transports sit over this layer and hold no operation logic of
their own:

- the FastAPI app (``app/main.py``) — parses query parameters, calls
  a service function, and turns a ``ServiceError`` into a
  ``JSONResponse`` with its status;
- the in-process connector (``app/local_connector.py``) — calls the
  same functions directly for the standalone transport and returns
  the same envelope dicts.

Because the semantics live in one place, a contract change is one
edit inherited by both transports, and an internal change that
alters no operation's inputs or outputs stays in sync by
construction. ``api_version`` therefore versions this layer's
contract (see ``app/versioning.py``).

This module must not import FastAPI or pydantic: the standalone
transport loads it inside the frontend's process, where neither is
installed. Provenance and warnings travel as plain dicts with the
same fields the pydantic models in ``app/models.py`` serialise.

Parameter validation that FastAPI's ``Query`` constraints apply on
the HTTP path (required codes, numeric ranges, the event-detail
group patterns) is applied here as ``bad_request`` ServiceErrors,
so the local transport rejects the same values the HTTP transport
rejects with a 422 before the route body runs.
"""

from __future__ import annotations

import datetime
import sqlite3
from pathlib import Path

from . import config, db, dev_dda_store, lc_store, store, store_format
from .config import API_VERSION, LABEL_PRIORITY
from .versioning import check_version


class ServiceError(Exception):
    """An operation failure, in transport-neutral form.

    ``status`` is the HTTP status the hosted transport answers
    with; ``code`` and ``message`` are the error object's fields;
    ``extra`` carries any further error fields (the version gate's
    ``expected``/``served``). ``provenance`` and ``warnings`` are
    the envelope pieces as they stood when the failure was raised —
    most failures carry the gate's warnings, but the
    not-configured failures (the routes' ``_db_required`` /
    ``_lc_missing`` envelopes) carry an empty warnings list, and
    the raise sites below preserve that distinction.
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        provenance: dict,
        warnings: list | None = None,
        extra: dict | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.provenance = provenance
        self.warnings = warnings if warnings is not None else []
        self.extra = extra

    def envelope(self) -> dict:
        """The full error envelope, in the ApiResponse shape."""
        error: dict = {"code": self.code, "message": self.message}
        if self.extra:
            error.update(self.extra)
        return {
            "api_version": API_VERSION,
            "provenance": self.provenance,
            "warnings": self.warnings,
            "data": None,
            "error": error,
        }


# ----------------------------------------------------------------------
# Envelope + provenance helpers (the routes' _provenance / _version_gate
# / _db_required / _ok / _fail, as plain dicts and raises).
# ----------------------------------------------------------------------


def _prov(
    build_id: str | None = None,
    vintage: int | None = None,
    computed_at: str | None = None,
    source: str | None = None,
    message: str | None = None,
) -> dict:
    """A provenance stamp dict (the Provenance model's fields)."""
    return {
        "build_id": build_id,
        "vintage": vintage,
        "computed_at": computed_at,
        "source": source,
        "message": message,
    }


def _ok(provenance: dict, warnings: list, data: object) -> dict:
    return {
        "api_version": API_VERSION,
        "provenance": provenance,
        "warnings": warnings,
        "data": data,
        "error": None,
    }


def _fail(
    provenance: dict,
    warnings: list,
    status: int,
    code: str,
    message: str,
) -> ServiceError:
    return ServiceError(status, code, message, provenance, warnings)


def _provenance() -> tuple[dict, object]:
    """Load the provenance stamp and the usable DB path (or None).

    Returns (provenance, path_or_None). A missing or unreadable
    database is reported in the stamp's message, not raised: the
    caller decides whether that is a 503 (data endpoints) or just
    a stamp with nulls (health).
    """
    path = config.rollup_path()
    if path is None:
        return (
            _prov(
                source=None,
                message="No rollup DB configured: "
                "set ROLLUP_SQLITE to a rollup_poc_base.sqlite path "
                "(or ROLLUP_DUCKDB to a converted .duckdb).",
            ),
            None,
        )
    src = "rollup_duckdb" if path.suffix == ".duckdb" \
        else "rollup_sqlite"
    if not path.exists():
        return (
            _prov(
                source=src,
                message=f"Rollup DB configured via "
                f"{config.rollup_var()} but the file was not found.",
            ),
            None,
        )
    try:
        prov = store.fetch_provenance(path)
    except (sqlite3.Error, store_format.StoreFormatError) as exc:
        return (
            _prov(
                source=src,
                message=f"Could not read rollup DB provenance: {exc}",
            ),
            None,
        )
    if prov is None:
        return (
            _prov(
                source=src,
                message="Rollup DB contains no dyad_status_rollup rows.",
            ),
            path,
        )
    build_id, vintage, computed_at = prov
    return (
        _prov(
            build_id=build_id,
            vintage=vintage,
            computed_at=computed_at,
            source=src,
        ),
        path,
    )


def _gate(provenance: dict, expected: str | None) -> list:
    """Apply the version check. Returns the warnings list (empty
    unless warn mode produced a version_mismatch warning); raises
    the 409 ServiceError on a strict mismatch."""
    ok, detail = check_version(expected, config.version_mode())
    if ok:
        return [detail] if detail else []
    raise ServiceError(
        409,
        "version_mismatch",
        detail["message"],
        provenance,
        warnings=[],
        extra={
            "expected": detail["expected"],
            "served": detail["served"],
        },
    )


def _require_db(provenance: dict, path: object) -> None:
    """Raise the 503 db_not_configured error when no usable DB
    exists (the routes' _db_required envelope: warnings empty,
    message from the provenance stamp)."""
    if path is not None:
        return
    raise ServiceError(
        503,
        "db_not_configured",
        provenance.get("message") or "No rollup DB configured.",
        provenance,
        warnings=[],
    )


def _require_codes(
    provenance: dict, warnings: list, *codes: str | None
) -> None:
    """The Query(..., min_length=1) constraint on required ISO
    codes, as a service-level bad_request carrying the
    operation's own provenance and gate warnings."""
    if any(not c for c in codes):
        raise _fail(
            provenance, warnings, 400, "bad_request",
            "iso1 and iso2 are required (non-empty).",
        )


def _event_detail_db() -> tuple[Path | None, str, bool]:
    """Resolve the Event Detail endpoints' database (Dan,
    2026-11-30). Returns (path, source, fell_back): the slim
    event store (EVENT_DETAIL_SQLITE) when it is configured
    and the file exists; otherwise the poc_base mirror
    (MIRROR_SQLITE), with fell_back True when a slim store was
    configured but its file was not found — the caller names
    the fallback in the provenance, so a stale slim-store
    config cannot silently change what serves. (None, ...) only
    when no database is configured at all; a configured-but-
    missing slim path is returned as-is so the caller's
    existence check reports it as not found."""
    slim = config.event_detail_path()
    if slim is not None and slim.exists():
        return slim, "slim", False
    mirror = config._checked_mirror()
    if mirror is not None:
        return mirror, "mirror", slim is not None
    if slim is not None:
        return slim, "slim", False
    return None, "mirror", False


def _event_detail_served_note(source: str, fell_back: bool) -> str:
    """The provenance clause naming what served Event Detail."""
    if source == "slim":
        return "Event detail served from the slim event store."
    if fell_back:
        return (
            "Event detail served from the poc_base mirror "
            "(EVENT_DETAIL_SQLITE is configured but its file "
            "was not found — mirror fallback)."
        )
    return "Event detail served from the poc_base mirror."


def _dda_served_note(source: str, fell_back: bool) -> str:
    """The provenance clause naming what served DDA reads.

    Appended to the dev endpoints' DEV ONLY message; empty
    for a plain sidecar serve, so that message stays exactly
    as it was before the slim-store adapter (Dan, 2026-11-30).
    """
    if source == "slim":
        return " DDA served from the slim event store."
    if fell_back:
        return (
            " DDA served from the sidecar (EVENT_DETAIL_SQLITE"
            " is configured but its file was not found —"
            " sidecar fallback)."
        )
    return ""


def _geometry_served_note(source: str, fell_back: bool) -> str:
    """The provenance clause naming what served country
    geometry. Appended to the dev endpoint's DEV ONLY
    message; empty for a plain mirror serve, so that
    message stays exactly as it was before the slim-store
    geometry source (Dan, 2026-12-02). fell_back covers
    both resolution fallback (the slim file was not
    found) and content fallback (the slim store supplied
    no polygons) — the wording is true of either."""
    if source == "slim":
        return " Country geometry served from the slim event store."
    if fell_back:
        return (
            " Country geometry served from the poc_base"
            " mirror (the configured slim event store did"
            " not supply the geometry — mirror fallback)."
        )
    return ""


def _load_pill_by_dyad(as_of: str) -> dict | None:
    """{(iso1, iso2): exc45_max} from the predictive build's
    dyad_predictive_summary at one as-of, or None.

    Mirrors store._attach_predictive's access pattern
    (PREDICTIVE_SQLITE via config.predictive_path, read-only
    connection). The predictive DB is optional: unset, missing,
    or not a predictive store at all (no summary table — e.g.
    a bare file) degrades to None — the country fold then
    emits pill_p60 nulls and the endpoint still serves. A file
    that IS a predictive store but in the old format does NOT
    degrade: it raises StoreFormatError (the loud format
    rule), which the app maps to a 503.
    """
    from .config import predictive_path

    pp = predictive_path()
    if pp is None or not pp.exists():
        return None
    try:
        conn = db.connect(pp)
        try:
            has_summary = bool(conn.execute(
                "PRAGMA table_info(dyad_predictive_summary)"
            ).fetchall())
            if not has_summary:
                return None
            store_format.predictive_format(pp)  # format gate
            return {(r[0], r[1]): r[2] for r in conn.execute(
                "SELECT iso1, iso2, exc45_max"
                " FROM dyad_predictive_summary WHERE as_of = ?",
                (store_format.iso_to_jd(as_of),))}
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return None


# ----------------------------------------------------------------------
# v1 operations
# ----------------------------------------------------------------------


def health() -> dict:
    """Liveness only. Always succeeds, even with no database
    configured. Exempt from the version gate: a liveness probe
    must not fail because a caller forgot to declare a version."""
    provenance, path = _provenance()
    return _ok(
        provenance,
        [],
        {
            "status": "ok",
            "db_configured": path is not None,
        },
    )


def dyad_status(
    iso1: str | None = None,
    iso2: str | None = None,
    dyads: str | None = None,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """One dyad at one as-of (the full rollup row), or the bulk
    form: ``dyads`` as a comma-joined list of ISO1_ISO2 codes
    returns every requested dyad's row plus the codes that have
    none (Scan quick load)."""
    provenance, path = _provenance()
    warnings = _gate(provenance, expected_version)
    _require_db(provenance, path)
    if dyads:
        pairs: list[tuple[str, str]] = []
        for code in dyads.split(","):
            parts = code.strip().split("_")
            if len(parts) != 2 or not all(parts):
                raise _fail(
                    provenance, warnings, 400, "bad_request",
                    f"Malformed dyad code in dyads: {code!r} "
                    "(expected ISO1_ISO2).",
                )
            pairs.append((parts[0], parts[1]))
        if len(pairs) > 2000:
            raise _fail(
                provenance, warnings, 400, "bad_request",
                "dyads is capped at 2000 per request.",
            )
        try:
            effective, rows, absent = store.fetch_dyads(
                path, pairs, as_of)  # type: ignore[arg-type]
        except sqlite3.Error as exc:
            raise _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, {
            "as_of": effective, "rows": rows,
            "missing": absent})
    if not iso1 or not iso2:
        raise _fail(
            provenance, warnings, 400, "bad_request",
            "Provide iso1 and iso2, or dyads for the "
            "bulk form.",
        )
    try:
        row = store.fetch_dyad(path, iso1, iso2, as_of)  # type: ignore[arg-type]
    except sqlite3.Error as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup DB: {exc}",
        )
    if row is None:
        raise _fail(
            provenance, warnings, 404, "dyad_not_found",
            f"No rollup row for {iso1}_{iso2}"
            + (f" at {as_of}" if as_of else ""),
        )
    return _ok(provenance, warnings, row)


def watchlist(
    as_of: str | None = None,
    limit: int = 100,
    labels: list[str] | None = None,
    expected_version: str | None = None,
) -> dict:
    """Rollup rows at one as-of, in hot-first label-priority
    order. ``labels`` arrives as the HTTP layer delivers it (a
    list whose items may themselves be comma-separated); unknown
    labels are a 400, checked before the DB as on the route."""
    provenance, path = _provenance()
    warnings = _gate(provenance, expected_version)
    if not 1 <= limit <= 1000:
        raise _fail(
            provenance, warnings, 400, "bad_request",
            "limit must be between 1 and 1000.",
        )
    # Accept both repeated params and a single comma-separated one.
    wanted: list[str] | None = None
    if labels:
        wanted = []
        for item in labels:
            wanted.extend(
                part.strip() for part in item.split(",") if part.strip()
            )
        unknown = sorted(set(wanted) - set(LABEL_PRIORITY))
        if unknown:
            raise _fail(
                provenance, warnings, 400, "unknown_label",
                "Unknown label(s): " + ", ".join(unknown)
                + ". Valid labels: " + ", ".join(LABEL_PRIORITY) + ".",
            )
    _require_db(provenance, path)
    try:
        effective, rows = store.fetch_watchlist(
            path, as_of, wanted, limit  # type: ignore[arg-type]
        )
    except sqlite3.Error as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup DB: {exc}",
        )
    return _ok(
        provenance,
        warnings,
        {"as_of": effective, "count": len(rows), "rows": rows},
    )


def pcs_series(
    iso1: str | None = None,
    iso2: str | None = None,
    dyads: str | None = None,
    basic: bool = False,
    expected_version: str | None = None,
) -> dict:
    """The dyad's rollup history, oldest as-of first (a
    rollup-history series, not the PCS panel series). The bulk
    form (``dyads``, capped at 2000) returns every requested
    dyad's payload in one envelope; ``basic`` on the bulk form
    drops the DDA-derived annotations from those payloads."""
    provenance, path = _provenance()
    warnings = _gate(provenance, expected_version)
    _require_db(provenance, path)
    if dyads:
        pairs: list[tuple[str, str]] = []
        for code in dyads.split(","):
            parts = code.strip().split("_")
            if len(parts) != 2 or not all(parts):
                raise _fail(
                    provenance, warnings, 400, "bad_request",
                    f"Malformed dyad code in dyads: {code!r} "
                    "(expected ISO1_ISO2).",
                )
            pairs.append((parts[0], parts[1]))
        if len(pairs) > 2000:
            raise _fail(
                provenance, warnings, 400, "bad_request",
                "dyads is capped at 2000 per request.",
            )
        series: dict[str, dict] = {}
        absent: list[str] = []
        try:
            for a, b in pairs:
                rows = store.fetch_history(
                    path, a, b, basic=basic)  # type: ignore[arg-type]
                if not rows:
                    absent.append(f"{a}_{b}")
                    continue
                payload = store.build_series(a, b, rows, path)  # type: ignore[arg-type]
                predictive_sets = \
                    store.fetch_predictive_sets(
                        a, b, basic=basic)
                if predictive_sets is not None:
                    payload["predictive_sets"] = \
                        predictive_sets
                series[f"{a}_{b}"] = payload
        except sqlite3.Error as exc:
            raise _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, {
            "series": series, "missing": absent})
    if not iso1 or not iso2:
        raise _fail(
            provenance, warnings, 400, "bad_request",
            "Provide iso1 and iso2, or dyads for the "
            "bulk form.",
        )
    try:
        rows = store.fetch_history(path, iso1, iso2)  # type: ignore[arg-type]
    except sqlite3.Error as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup DB: {exc}",
        )
    if not rows:
        raise _fail(
            provenance, warnings, 404, "dyad_not_found",
            f"No rollup history for {iso1}_{iso2}.",
        )
    payload = store.build_series(iso1, iso2, rows, path)  # type: ignore[arg-type]
    predictive_sets = store.fetch_predictive_sets(iso1, iso2)
    if predictive_sets is not None:
        payload["predictive_sets"] = predictive_sets
    return _ok(provenance, warnings, payload)


def census(
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """Label counts at one as-of (latest as-of when omitted),
    plus the LC-03 cooling block when the rollup carries the
    preprocessed cooling flags."""
    provenance, path = _provenance()
    warnings = _gate(provenance, expected_version)
    _require_db(provenance, path)
    try:
        effective, counts, total = store.fetch_census(
            path, as_of  # type: ignore[arg-type]
        )
        cooling = store.fetch_census_cooling(
            path, effective  # type: ignore[arg-type]
        )
    except sqlite3.Error as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup DB: {exc}",
        )
    payload: dict = {
        "as_of": effective, "total": total, "counts": counts,
    }
    # LC-03 cooling block: present only when the rollup was
    # built with the preprocessed cooling flags; the key is
    # absent entirely on a pre-cooling rollup (see
    # store.fetch_census_cooling).
    if cooling is not None:
        payload["cooling"] = cooling
    return _ok(provenance, warnings, payload)


def census_series(
    expected_version: str | None = None,
) -> dict:
    """Label counts per as-of, oldest first: the
    composition-over-time series."""
    provenance, path = _provenance()
    warnings = _gate(provenance, expected_version)
    _require_db(provenance, path)
    try:
        rows = store.fetch_census_series(path)  # type: ignore[arg-type]
    except sqlite3.Error as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup DB: {exc}",
        )
    return _ok(
        provenance,
        warnings,
        {
            "dates": [r["as_of"] for r in rows],
            "rows": rows,
        },
    )


# ----------------------------------------------------------------------
# DEV ONLY — DDA sidecar operations (/dev/).
# NOT part of the v1 contract. They read the DDA database — the slim
# event store's dda table when EVENT_DETAIL_SQLITE is configured and
# present, else the DDA sidecar (DDA_SQLITE); config.dda_db resolves
# it (Dan, 2026-11-30) — plus the CAMEO sets (DDA_SETS_JSON); either
# unset means 503, same discipline as the v1 data endpoints.
# ----------------------------------------------------------------------


def _dev_provenance() -> tuple[dict, object, object, object]:
    """DDA database + sets + simplexes paths, or 503 provenance.

    Returns (provenance, dda_path_or_None, sets_path_or_None,
    simplexes_path_or_None). The DDA database resolves
    through config.dda_db (slim event store preferred, the
    sidecar as fallback — Dan, 2026-11-30); the provenance
    message names what served. The simplexes file is read
    as a CODE LIST ONLY (mapped set); its p-values are not
    read.
    """
    dda, source, fell_back = config.dda_db()
    sets_p = config.dda_sets_path()
    simplexes_p = config.dda_simplexes_path()
    if dda is None or sets_p is None or simplexes_p is None:
        missing = [
            n
            for n, p in (
                ("EVENT_DETAIL_SQLITE", dda),
                ("DDA_SQLITE", dda),
                ("DDA_SETS_JSON", sets_p),
                ("DDA_SIMPLEXES_JSON", simplexes_p),
            )
            if p is None
        ]
        return (
            _prov(
                source="dda_sidecar",
                message="DEV ONLY — not part of the v1 contract. "
                f"Missing configuration: {', '.join(missing)}.",
            ),
            None,
            None,
            None,
        )
    if not dda.exists() or not sets_p.exists() or not simplexes_p.exists():
        return (
            _prov(
                source="dda_sidecar",
                message="DEV ONLY — not part of the v1 contract. "
                "Configured DDA database, sets, or simplexes "
                "file not found.",
            ),
            None,
            None,
            None,
        )
    return (
        _prov(
            source="dda_sidecar",
            message="DEV ONLY — not part of the v1 contract."
            + _dda_served_note(source, fell_back),
        ),
        dda,
        sets_p,
        simplexes_p,
    )


def _dda_window(provenance: dict, warnings: list, window: int) -> None:
    """The Query(ge=1, le=365) constraint on the DDA window."""
    if not 1 <= window <= 365:
        raise _fail(
            provenance, warnings, 400, "bad_request",
            "window must be between 1 and 365.",
        )


def dda_daily(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    window: int = 60,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: per-day DDA composition for one dyad."""
    provenance, dda, sets_p, simplexes_p = _dev_provenance()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    _dda_window(provenance, warnings, window)
    _require_db(provenance, dda)
    try:
        conn = dev_dda_store.connect(dda)  # type: ignore[arg-type]
        try:
            sets = dev_dda_store.load_sets(sets_p)  # type: ignore[arg-type]
            mapped = dev_dda_store.load_mapped(simplexes_p)  # type: ignore[arg-type]
            meta = dev_dda_store.fetch_sidecar_meta(conn)
            header, rows = dev_dda_store.fetch_daily(
                conn, sets, mapped, iso1, iso2, as_of, window
            )
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(
        provenance,
        warnings,
        {**header, "sidecar": meta, "rows": rows},
    )


def dda_codes(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    window: int = 60,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: per-code DDA drivers for one dyad."""
    provenance, dda, sets_p, simplexes_p = _dev_provenance()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    _dda_window(provenance, warnings, window)
    _require_db(provenance, dda)
    try:
        conn = dev_dda_store.connect(dda)  # type: ignore[arg-type]
        try:
            sets = dev_dda_store.load_sets(sets_p)  # type: ignore[arg-type]
            mapped = dev_dda_store.load_mapped(simplexes_p)  # type: ignore[arg-type]
            meta = dev_dda_store.fetch_sidecar_meta(conn)
            header, rows = dev_dda_store.fetch_codes(
                conn, sets, mapped, iso1, iso2, as_of, window
            )
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(
        provenance,
        warnings,
        {**header, "sidecar": meta, "rows": rows},
    )


def dda_joint(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    window: int = 60,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: daily joint compositions (simplex extension,
    Dan 2026-10-28). Reads simplex VALUES via
    DDA_SIMPLEXES_JSON — the daily/codes operations use that
    file as a code list only."""
    provenance, dda, sets_p, simplexes_p = _dev_provenance()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    _dda_window(provenance, warnings, window)
    _require_db(provenance, dda)
    try:
        conn = dev_dda_store.connect(dda)  # type: ignore[arg-type]
        try:
            simplexes = dev_dda_store.load_simplexes(simplexes_p)  # type: ignore[arg-type]
            meta = dev_dda_store.fetch_sidecar_meta(conn)
            header, rows = dev_dda_store.fetch_joint(
                conn, simplexes, iso1, iso2, as_of, window
            )
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(
        provenance,
        warnings,
        {**header, "sidecar": meta, "rows": rows},
    )


def country_aggregates(
    as_of: str | None = None,
    dyads: str | None = None,
    view: str = "involvement",
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: per-country rollup aggregates + country
    polygons for the Context choropleth (Dan, 2026-11-03).
    Needs the rollup AND a geometry source; either unset means
    503, same discipline as the other dev endpoints. The
    geometry source resolves through config.geometry_db (Dan,
    2026-12-02): the slim event store preferred, the poc_base
    mirror as fallback. Scoped mode (Scan context map,
    2026-11-13): ``dyads`` restricts the fold to the given
    dyads in BOTH slices and ``view`` picks the fed slot(s);
    rows also carry n_flagged and pill_p60."""
    from . import country_store

    rollup = config.rollup_path()
    geometry, geo_source, geo_fell_back = \
        config.geometry_db()
    if rollup is None or geometry is None:
        missing = [
            n
            for n, p in (("ROLLUP_SQLITE or ROLLUP_DUCKDB", rollup),
                         ("EVENT_DETAIL_SQLITE or "
                          "MIRROR_SQLITE", geometry))
            if p is None
        ]
        provenance = _prov(
            source="dev",
            message="DEV ONLY — not part of the v1 contract. "
            f"Missing configuration: {', '.join(missing)}.",
        )
        warnings = _gate(provenance, expected_version)
        raise _fail(
            provenance, warnings, 503, "db_missing",
            f"Missing configuration: {', '.join(missing)}.",
        )
    provenance = _prov(
        source="dev",
        message="DEV ONLY — not part of the v1 contract.",
    )
    warnings = _gate(provenance, expected_version)
    if view not in ("involvement", "targets", "sources"):
        raise _fail(
            provenance, warnings, 400, "bad_view",
            f"Unknown view: {view!r} (expected involvement, "
            "targets, or sources).",
        )
    dyad_set: set[tuple[str, str]] | None = None
    if dyads is not None:
        dyad_set = set()
        for token in dyads.split(","):
            token = token.strip()
            if not token:
                continue
            parts = token.split("_")
            if len(parts) != 2 or not all(parts):
                raise _fail(
                    provenance, warnings, 400, "bad_dyads",
                    f"Malformed dyad: {token!r} "
                    "(expected ISO1_ISO2).",
                )
            dyad_set.add((parts[0], parts[1]))
    if not rollup.exists() or not geometry.exists():
        raise _fail(
            provenance, warnings, 503, "db_missing",
            "Configured rollup or geometry-store file "
            "not found.",
        )
    try:
        rconn = country_store.connect(rollup)
        try:
            gconn = country_store.connect(geometry)
            try:
                # Content-level fallback: a slim
                # store whose country table supplies
                # no polygons defers to the mirror
                # when one is configured.
                fb_conn = None
                fb_source = None
                if geo_source == "slim":
                    mirror = config.mirror_path()
                    if mirror is not None \
                            and mirror != geometry \
                            and mirror.exists() \
                            and not config.is_slim_store(mirror):
                        fb_conn = country_store.connect(
                            mirror)
                        fb_source = "mirror"
                try:
                    effective = country_store._latest_as_of(
                        rconn, as_of)
                    pill_by_dyad = (
                        _load_pill_by_dyad(effective)
                        if effective is not None else None)
                    data = country_store.fetch_country_aggregates(
                        rconn, gconn, as_of, dyads=dyad_set,
                        view=view, pill_by_dyad=pill_by_dyad,
                        geometry_source=geo_source,
                        fallback_geometry_conn=fb_conn,
                        fallback_geometry_source=fb_source)
                finally:
                    if fb_conn is not None:
                        fb_conn.close()
            finally:
                gconn.close()
        finally:
            rconn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup or geometry store: {exc}",
        )
    served = data.get("geometry_source", geo_source)
    provenance = _prov(
        source="dev",
        message="DEV ONLY — not part of the v1 contract."
        + _geometry_served_note(
            served, geo_fell_back or served != geo_source),
    )
    return _ok(provenance, warnings, data)


def _event_detail_gate(
    expected_version: str | None,
) -> tuple[object, str, bool, object, dict, list]:
    """The shared config gate of the two event-detail
    operations: resolves the database + simplexes file and
    runs the version gate, in the routes' order on both
    branches — on the missing-config branch the gate runs on
    the missing-config provenance before the db_missing
    failure is raised. Returns (db, source, fell_back,
    simplexes_p, provenance, warnings) on the configured
    path."""
    db, source, fell_back = _event_detail_db()
    simplexes_p = config.dda_simplexes_path()
    if db is None or simplexes_p is None:
        missing = []
        if db is None:
            missing += ["EVENT_DETAIL_SQLITE", "MIRROR_SQLITE"]
        if simplexes_p is None:
            missing.append("DDA_SIMPLEXES_JSON")
        provenance = _prov(
            source="dev",
            message="DEV ONLY — not part of the v1 contract. "
            f"Missing configuration: {', '.join(missing)}.",
        )
        warnings = _gate(provenance, expected_version)
        raise _fail(
            provenance, warnings, 503, "db_missing",
            f"Missing configuration: {', '.join(missing)}.",
        )
    provenance = _prov(
        source="dev",
        message="DEV ONLY — not part of the v1 contract. "
        + _event_detail_served_note(source, fell_back),
    )
    warnings = _gate(provenance, expected_version)
    return db, source, fell_back, simplexes_p, provenance, warnings


def event_detail(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: event-level aggregates for one dyad (Event
    detail page, Dan 2026-11-16). Served from the slim event
    store when EVENT_DETAIL_SQLITE is configured and present,
    else from the poc_base mirror; the provenance names which.
    Needs a database AND the simplexes file; either unset
    means 503. The set shares additionally read DDA_SETS_JSON
    when it is configured — without it (or with an unreadable
    file) only that block degrades to null."""
    from . import event_detail_store

    db, source, fell_back, simplexes_p, provenance, warnings = \
        _event_detail_gate(expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    if not db.exists() or not simplexes_p.exists():  # type: ignore[attr-defined]
        raise _fail(
            provenance, warnings, 503, "db_missing",
            "Configured event-detail database or simplexes "
            "file not found.",
        )
    try:
        conn = event_detail_store.connect(db)  # type: ignore[arg-type]
        try:
            simplexes = dev_dda_store.load_simplexes(simplexes_p)  # type: ignore[arg-type]
            sets = None
            sets_p = config.dda_sets_path()
            if sets_p is not None and sets_p.exists():
                try:
                    sets = dev_dda_store.load_sets(sets_p)
                except (OSError, ValueError):
                    sets = None
            data = event_detail_store.fetch_event_detail(
                conn, simplexes, iso1, iso2, as_of, sets=sets,
                source=source)
        finally:
            conn.close()
    except event_detail_store.EventDetailLimitExceeded \
            as exc:
        raise _fail(
            provenance, warnings, 503,
            "event_detail_limit", str(exc),
        )
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read event detail database: {exc}",
        )
    return _ok(provenance, warnings, data)


_EVENT_DETAIL_GROUP_KINDS = (
    "geo", "region", "actor_source", "actor_target", "pair",
    "outlet", "subtype", "set", "state", "tone_bin",
)


def event_detail_group(
    iso1: str,
    iso2: str,
    window: str,
    kind: str,
    key: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: CAMEO-level drill-down for one group on the
    Event detail page (Dan, 2026-11-16). Same database +
    simplexes gate as event_detail; kind=set additionally
    needs DDA_SETS_JSON. A malformed key is a 400. ``window``
    and ``kind`` carry the routes' Query patterns, validated
    here."""
    from . import event_detail_store

    db, source, fell_back, simplexes_p, provenance, warnings = \
        _event_detail_gate(expected_version)
    _require_codes(provenance, warnings, iso1, iso2, key)
    if window not in ("7", "28"):
        raise _fail(
            provenance, warnings, 400, "bad_request",
            "window must be '7' or '28'.",
        )
    if kind not in _EVENT_DETAIL_GROUP_KINDS:
        raise _fail(
            provenance, warnings, 400, "bad_request",
            f"Unknown kind: {kind!r}.",
        )
    if not db.exists() or not simplexes_p.exists():  # type: ignore[attr-defined]
        raise _fail(
            provenance, warnings, 503, "db_missing",
            "Configured event-detail database or simplexes "
            "file not found.",
        )
    try:
        conn = event_detail_store.connect(db)  # type: ignore[arg-type]
        try:
            simplexes = dev_dda_store.load_simplexes(simplexes_p)  # type: ignore[arg-type]
            sets = None
            sets_p = config.dda_sets_path()
            if sets_p is not None and sets_p.exists():
                try:
                    sets = dev_dda_store.load_sets(sets_p)
                except (OSError, ValueError):
                    sets = None
            if kind == "set" and sets is None:
                raise _fail(
                    provenance, warnings, 503, "sets_missing",
                    "CAMEO set membership is not configured "
                    "(DDA_SETS_JSON).",
                )
            try:
                labels = event_detail_store.cameo_labels(
                    simplexes_p)  # type: ignore[arg-type]
            except (OSError, ValueError):
                labels = None
            data = event_detail_store.fetch_group_detail(
                conn, simplexes, iso1, iso2, as_of,
                int(window), kind, key, sets=sets,
                labels=labels, source=source)
        finally:
            conn.close()
    except event_detail_store.EventDetailLimitExceeded \
            as exc:
        raise _fail(
            provenance, warnings, 503,
            "event_detail_limit", str(exc),
        )
    except ValueError as exc:
        raise _fail(
            provenance, warnings, 400, "bad_request",
            str(exc),
        )
    except (sqlite3.Error, OSError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read event detail database: {exc}",
        )
    return _ok(provenance, warnings, data)


def dev_health(
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: overall system health for the Context page
    (Dan, 2026-11-03). Needs all three stores AS SERVED
    (revised 2026-12-22, Dan): the rollup via
    config.rollup_path, the DDA via config.dda_db (slim event
    store preferred, sidecar fallback) and the events via
    _event_detail_db (slim preferred, mirror fallback), so a
    slim-only deployment serves health instead of 503ing. Any
    source unconfigured means 503. A store with no data at or
    before the as-of yields a no_data block, not a 404."""
    from . import health_store

    rollup = config.rollup_path()
    dda, dda_source, _dda_fell_back = config.dda_db()
    events, events_source, _ev_fell_back = _event_detail_db()
    if rollup is None or dda is None or events is None:
        missing = [
            n
            for n, p in (("ROLLUP_SQLITE or ROLLUP_DUCKDB", rollup),
                         ("DDA_SQLITE or EVENT_DETAIL_SQLITE", dda),
                         ("MIRROR_SQLITE or EVENT_DETAIL_SQLITE",
                          events))
            if p is None
        ]
        provenance = _prov(
            source="dev",
            message="DEV ONLY — not part of the v1 contract. "
            f"Missing configuration: {', '.join(missing)}.",
        )
        warnings = _gate(provenance, expected_version)
        raise _fail(
            provenance, warnings, 503, "db_missing",
            f"Missing configuration: {', '.join(missing)}.",
        )
    provenance = _prov(
        source="dev",
        message="DEV ONLY — not part of the v1 contract.",
    )
    warnings = _gate(provenance, expected_version)
    if not rollup.exists() or not dda.exists() \
            or not events.exists():
        raise _fail(
            provenance, warnings, 503, "db_missing",
            "Configured rollup, DDA, or event-store file not found.",
        )
    try:
        rconn = health_store.connect(rollup)
        try:
            dconn = health_store.connect(dda)
            try:
                econn = health_store.connect(events)
                try:
                    data = health_store.fetch_health(
                        rconn, dconn, econn, as_of,
                        dda_source=dda_source,
                        events_source=events_source)
                finally:
                    econn.close()
            finally:
                dconn.close()
        finally:
            rconn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup, DDA, or event store: {exc}",
        )
    return _ok(provenance, warnings, data)


# ----------------------------------------------------------------------
# DEV ONLY — Look-Closer operations (/lc/).
# NOT part of the v1 contract. Every envelope's provenance message
# is exactly "LC DEV ONLY — not part of the v1 contract." The /lc/
# operations apply the SAME version gate as /dev/ (Dan, 2026-10-30).
# LC-01/02/05 read the rollup; LC-07 reads the DDA database plus
# the mapped code list (DDA_SIMPLEXES_JSON); LC-06 reads the DDA
# database plus the simplex list; LC-08 and LC-09 read the rollup
# only. Missing config means 503. Unknown dyads return 200 with
# empty rows/nulls, never 404.
#
# LC-07/LC-06 effective as-of (Dan, 2026-10-30, flag 3): when the
# dyad has a rollup row at or before the requested as-of, the
# rollup's latest such as-of is the effective as-of for LC-07/06
# too, so all figures describe the same day. When the dyad has no
# rollup row, LC-07/06 fall back to the /dev/ DDA pattern
# (requested verbatim, or latest DDA date when omitted).
# ----------------------------------------------------------------------


def _lc_rollup() -> tuple[dict, object]:
    """Rollup path + LC provenance (message exactly LC_DEV)."""
    path = config.rollup_path()
    if path is None or not path.exists():
        return (
            _prov(
                source="rollup_sqlite",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            None,
        )
    try:
        prov = store.fetch_provenance(path)
    except sqlite3.Error:
        return (
            _prov(
                source="rollup_sqlite",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            None,
        )
    if prov is None:
        return (
            _prov(
                source="rollup_sqlite",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            path,
        )
    build_id, vintage, computed_at = prov
    return (
        _prov(
            build_id=build_id,
            vintage=vintage,
            computed_at=computed_at,
            source="rollup_sqlite",
            message=lc_store.LC_PROVENANCE_MESSAGE,
        ),
        path,
    )


def _lc_dda() -> tuple[dict, object, object]:
    """DDA database + mapped-list paths + LC provenance.

    LC-07 needs the DDA database and DDA_SIMPLEXES_JSON
    only (the mapped code list); it does not need
    DDA_SETS_JSON. The database resolves through
    config.dda_db (slim event store preferred, sidecar
    fallback — Dan, 2026-11-30); the LC provenance message
    stays the fixed LC string, and LC-07's payload stamp
    (fetch_sidecar_meta) names what served.
    """
    dda, _source, _fell_back = config.dda_db()
    simplexes_p = config.dda_simplexes_path()
    if dda is None or simplexes_p is None:
        return (
            _prov(
                source="dda_sidecar",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            None,
            None,
        )
    if not dda.exists() or not simplexes_p.exists():
        return (
            _prov(
                source="dda_sidecar",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            None,
            None,
        )
    return (
        _prov(
            source="dda_sidecar",
            message=lc_store.LC_PROVENANCE_MESSAGE,
        ),
        dda,
        simplexes_p,
    )


def _lc_missing(provenance: dict, detail: str) -> ServiceError:
    """The LC 503: provenance message stays exactly LC_DEV;
    the missing-config detail lives in the error message
    (warnings empty, as on the routes)."""
    return ServiceError(
        503, "db_not_configured", detail, provenance, warnings=[]
    )


def _lc_rollup_op(
    fetch,
    iso1: str,
    iso2: str,
    as_of: str | None,
    expected_version: str | None,
) -> dict:
    """The shared shape of the rollup-only LC operations
    (lc-01/02/05/08/09): LC provenance, gate, missing check,
    one lc_store fetch."""
    provenance, path = _lc_rollup()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    if path is None:
        raise _lc_missing(
            provenance,
            "LC DEV ONLY — no usable rollup DB: set ROLLUP_SQLITE "
            "to a rollup_poc_base.sqlite path.",
        )
    try:
        conn = lc_store.connect(path)  # type: ignore[arg-type]
        try:
            data = fetch(conn, iso1, iso2, as_of)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read rollup DB: {exc}",
        )
    return _ok(provenance, warnings, data)


def lc_01(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-01 verdict ribbon days."""
    return _lc_rollup_op(
        lc_store.fetch_lc01, iso1, iso2, as_of, expected_version)


def lc_02(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-02 confidence-gauge rows."""
    return _lc_rollup_op(
        lc_store.fetch_lc02, iso1, iso2, as_of, expected_version)


def lc_05(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-05 driver chips."""
    return _lc_rollup_op(
        lc_store.fetch_lc05, iso1, iso2, as_of, expected_version)


def lc_08(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-08 usual-range bullet bars."""
    return _lc_rollup_op(
        lc_store.fetch_lc08, iso1, iso2, as_of, expected_version)


def lc_09(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-09 peer strip."""
    return _lc_rollup_op(
        lc_store.fetch_lc09, iso1, iso2, as_of, expected_version)


def _lc_effective_as_of(
    iso1: str, iso2: str, as_of: str | None
) -> str | None:
    """The LC-07/06 effective as-of: the rollup's latest as-of
    at or before the requested one for this dyad, or the
    requested as-of verbatim when the rollup cannot supply one
    (absent, unusable, or wrong-format — the fallback is the
    routes' standing contract for these two operations)."""
    effective = None
    rollup_path = config.rollup_path()
    if rollup_path is not None and rollup_path.exists():
        try:
            rconn = lc_store.connect(rollup_path)  # type: ignore[arg-type]
            try:
                effective = lc_store.resolve_rollup_as_of(
                    rconn, iso1, iso2, as_of)
            finally:
                rconn.close()
        except (sqlite3.Error, store_format.StoreFormatError):
            effective = None
    return effective if effective is not None else as_of


def lc_07(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-07 volume reality check (DDA sidecar +
    mapped code list, rollup-pinned effective as-of)."""
    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    if dda is None or simplexes_p is None:
        raise _lc_missing(
            provenance,
            "LC DEV ONLY — no usable DDA sidecar: set DDA_SQLITE "
            "and DDA_SIMPLEXES_JSON (mapped code list).",
        )
    call_as_of = _lc_effective_as_of(iso1, iso2, as_of)
    try:
        conn = lc_store.connect(dda)  # type: ignore[arg-type]
        try:
            mapped = dev_dda_store.load_mapped(simplexes_p)  # type: ignore[arg-type]
            meta = dev_dda_store.fetch_sidecar_meta(conn)
            data = lc_store.fetch_lc07(
                conn, mapped, iso1, iso2, call_as_of)
            data["sidecar"] = meta
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(provenance, warnings, data)


def lc_06(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: LC-06 then-and-now mix bars (DDA sidecar +
    simplex list, rollup-pinned effective as-of)."""
    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    if dda is None or simplexes_p is None:
        raise _lc_missing(
            provenance,
            "LC DEV ONLY — no usable DDA sidecar: set DDA_SQLITE "
            "and DDA_SIMPLEXES_JSON (simplex list).",
        )
    call_as_of = _lc_effective_as_of(iso1, iso2, as_of)
    try:
        conn = lc_store.connect(dda)  # type: ignore[arg-type]
        try:
            simplexes = dev_dda_store.load_simplexes(simplexes_p)  # type: ignore[arg-type]
            data = lc_store.fetch_lc06(
                conn, simplexes, iso1, iso2, call_as_of)
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(provenance, warnings, data)


def lc_hybrid(
    iso1: str,
    iso2: str,
    as_of: str | None = None,
    model: str = "F2",
    half_life: float = 7.0,
    w_cap: float = 0.0,
    w_alpha: float = 1.0,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: hybrid forecast (O1 default: F2, 60-day,
    multi-origin) over the sequential-Bayesian trend of the
    DDA daily joints (Dan, 2026-11-03: half-life 7d, cap 0 =
    uncapped, exponent 1 defaults; R&D page exposes all
    three). Model selectable: F0p/F0m/F1/F2; F3 excluded.
    Unknown dyads and short histories return 200 with a
    status payload, never 404. The parameter validation runs
    before the missing-config check, as on the route."""
    from . import hybrid_forecast, hybrid_store

    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    _require_codes(provenance, warnings, iso1, iso2)
    if model not in hybrid_forecast.HYBRID_MODELS:
        raise _fail(
            provenance, warnings, 400, "bad_model",
            f"Unknown hybrid model {model!r}; expected one of "
            f"{', '.join(hybrid_forecast.HYBRID_MODELS)}.",
        )
    if half_life <= 0:
        raise _fail(
            provenance, warnings, 400, "bad_trend",
            "half_life must be positive.",
        )
    if w_cap < 0:
        raise _fail(
            provenance, warnings, 400, "bad_trend",
            "w_cap must be non-negative (0 = uncapped).",
        )
    if w_alpha < 0:
        raise _fail(
            provenance, warnings, 400, "bad_trend",
            "w_alpha must be non-negative.",
        )
    if dda is None or simplexes_p is None:
        raise _lc_missing(
            provenance,
            "LC DEV ONLY — no usable DDA sidecar: set DDA_SQLITE "
            "and DDA_SIMPLEXES_JSON (mapped code list).",
        )
    try:
        rollup_conn = None
        rollup_path = config.rollup_path()
        if rollup_path is not None and rollup_path.exists():
            try:
                rollup_conn = lc_store.connect(rollup_path)  # type: ignore[arg-type]
            except sqlite3.Error:
                rollup_conn = None
        conn = lc_store.connect(dda)  # type: ignore[arg-type]
        try:
            simplexes = dev_dda_store.load_simplexes(simplexes_p)  # type: ignore[arg-type]
            data = hybrid_store.fetch_hybrid(
                rollup_conn, conn, simplexes, iso1, iso2, as_of,
                model=model, half_life_days=half_life,
                w_cap=w_cap, w_alpha=w_alpha)
        finally:
            conn.close()
            if rollup_conn is not None:
                rollup_conn.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(provenance, warnings, data)


# ----------------------------------------------------------------------
# DEV ONLY — PoC pipeline / extent / anchors operations (/dev/).
# These serve the R&D page: the PoC pipeline figures, the record
# extents that seed its timeframe defaults, and the forecast
# spectrum's reference anchors.
# ----------------------------------------------------------------------


def poc_pipeline(
    body: object,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: PoC analytics pipeline for the R&D page
    (2026-11-17): the original PoC dashboard's Lund-state
    figures computed by app/poc_pipeline from the DDA sidecar.
    The request body IS the PoC POST body (the poc_app
    contract); a "setshare" key is accepted and ignored. A
    non-dict body (including an unparseable one, which the
    HTTP adapter hands over as None) is a 400 bad_body."""
    from . import poc_pipeline as poc

    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    if dda is None or simplexes_p is None:
        raise _lc_missing(
            provenance,
            "POC PIPELINE — no usable DDA sidecar: set "
            "DDA_SQLITE and DDA_SIMPLEXES_JSON.",
        )
    if not isinstance(body, dict):
        raise _fail(provenance, warnings, 400, "bad_body",
                    "Request body must be a JSON object.")
    dyad_id = str(body.get("dyad_id") or "")
    parts = dyad_id.split("_")
    timeframe = body.get("timeframe") or {}
    start = str(timeframe.get("start") or "")
    end = str(timeframe.get("end") or "")
    if len(parts) != 2 or not all(parts) or not start or not end:
        raise _fail(
            provenance, warnings, 400, "bad_body",
            "Body needs dyad_id 'ISO1_ISO2' and timeframe "
            "{start, end}.")
    iso1, iso2 = parts
    try:
        conn = lc_store.connect(dda)  # type: ignore[arg-type]
        try:
            simplexes = dev_dda_store.load_simplexes(
                simplexes_p)  # type: ignore[arg-type]
            crosswalk = poc.crosswalk_from_simplexes(
                simplexes)
            records = poc.load_records(
                conn, iso1, iso2, start, end)
            corpus = None
            if (body.get("tfidf") or {}).get("enabled"):
                corpus = poc.load_corpus(
                    conn, iso1, iso2, start, end)
            volume = poc.load_daily_volume(
                conn, iso1, iso2, start, end)
            data = poc.run_pipeline(
                body, records, corpus, crosswalk, volume)
        finally:
            conn.close()
    except (ValueError, TypeError) as exc:
        raise _fail(provenance, warnings, 400, "bad_config",
                    str(exc))
    except (sqlite3.Error, OSError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(provenance, warnings, data)


def poc_extent(
    iso1: str,
    iso2: str,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: the dyad's record extent in the DDA sidecar,
    for the R&D page's timeframe defaults/clamps (2026-11-18)."""
    from . import poc_pipeline as poc

    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    if dda is None or simplexes_p is None:
        raise _lc_missing(
            provenance,
            "POC EXTENT — no usable DDA sidecar: set "
            "DDA_SQLITE and DDA_SIMPLEXES_JSON.",
        )
    try:
        conn = lc_store.connect(dda)  # type: ignore[arg-type]
        try:
            data = poc.record_extent(conn, iso1, iso2)
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    data = {"dyad": f"{iso1}_{iso2}", **data}
    return _ok(provenance, warnings, data)


def frame_extent(
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: the whole DDA sidecar's record extent
    (2026-11-19): the frontend seeds its default as-of from
    `last`."""
    from . import poc_pipeline as poc

    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    if dda is None or simplexes_p is None:
        raise _lc_missing(
            provenance,
            "FRAME EXTENT — no usable DDA sidecar: set "
            "DDA_SQLITE and DDA_SIMPLEXES_JSON.",
        )
    try:
        conn = lc_store.connect(dda)  # type: ignore[arg-type]
        try:
            data = poc.frame_extent(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar: {exc}",
        )
    return _ok(provenance, warnings, data)


def anchors(
    iso1: str,
    iso2: str,
    start: str | None = None,
    as_of: str | None = None,
    expected_version: str | None = None,
) -> dict:
    """DEV ONLY: reference anchors for the R&D forecast
    spectrum (2026-11-25): the simplex-hull diagnostic's
    population references plus the dyad's own trait, computed
    by app/anchors from the DDA sidecar (the mixes) and the
    rollup (the sufficient stratum). Optional start / as_of
    bound every referent to a date window. The date
    validation runs before the missing-config check, as on
    the route."""
    from . import anchors as anchors_mod

    provenance, dda, simplexes_p = _lc_dda()
    warnings = _gate(provenance, expected_version)
    for param, value in (("start", start),
                         ("as_of", as_of)):
        if value is not None:
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                raise _fail(
                    provenance, warnings, 400,
                    f"bad_{param}",
                    f"{param} must be an ISO date "
                    f"(YYYY-MM-DD), got {value!r}.",
                )
    _, rollup = _lc_rollup()
    if dda is None or simplexes_p is None or rollup is None:
        raise _lc_missing(
            provenance,
            "ANCHORS — no usable DDA sidecar or rollup DB: "
            "set DDA_SQLITE, DDA_SIMPLEXES_JSON and "
            "ROLLUP_SQLITE.",
        )
    try:
        data = anchors_mod.build_payload(
            dda, rollup, simplexes_p, iso1, iso2,  # type: ignore[arg-type]
            start=start, as_of=as_of)
    except (sqlite3.Error, OSError) as exc:
        raise _fail(
            provenance, warnings, 503, "db_error",
            f"Could not read DDA sidecar or rollup DB: {exc}",
        )
    return _ok(provenance, warnings, data)
