"""schwarzschild-backend v1 — a thin serving layer.

This app serves precomputed schwarzschild PoC analytics products
(the rollup SQLite database) to a Streamlit frontend. It does not
recompute any statistics: PCS, rollup, temperature, and anomaly
logic live in the analytics repo, and this service only reads the
products they build. If a value is not in the rollup, v1 does not
invent it (see ``app/store.py:build_series``).

Endpoints (all responses carry the provenance envelope; see
``app/models.py:ApiResponse``):

- ``GET /health`` — liveness only. Always 200 with ``status: ok``,
  even with no database configured. It is exempt from the version
  gate: a liveness probe must not fail because a caller forgot to
  declare a version.
- ``GET /dyad-status?iso1=&iso2=&as_of=`` — one dyad at one as-of,
  the full rollup row. ``as_of`` is optional; without it the dyad's
  latest as-of is used.
- ``GET /watchlist?as_of=&limit=&labels=`` — rollup rows at one
  as-of, full rows with support fields, in hot-first label-priority
  order as a first pass (see config.LABEL_PRIORITY). ``as_of`` is
  optional (latest as-of when omitted). ``labels`` repeats
  (``?labels=hot&labels=drifting``) or takes a comma-separated
  value; unknown labels are a 400.
- ``GET /pcs-series?iso1=&iso2=`` — the dyad's rollup history,
  oldest as-of first. This is a rollup-history series, not the PCS
  panel series (panel-only fields are not in the rollup). Each row
  carries the stored anomaly series (``anomaly_composite``,
  ``anomaly_composite_raw``, ``anomaly_max3d``) alongside the
  per-set blocks. A bulk form (``?dyads=A_B,C_D``, capped at
  2000) returns every requested dyad's payload in one response
  (``{series, missing}``), mirroring /dyad-status — the Scan —
  Interest page's quick load; ``&basic=1`` on the bulk form
  drops the DDA-derived annotations from those payloads.
- ``GET /census?as_of=`` — label counts at one as-of (latest
  as-of when omitted). An as-of with no rows returns all-zero
  counts, not an error, mirroring the watchlist. When the
  rollup carries the preprocessed cooling flags, the payload
  also carries a ``cooling`` block (LC-03: per-label cooling
  counts at both thresholds, also-flagged counts, and the
  flag cross over sufficient dyads); the key is absent on a
  pre-cooling rollup.
- ``GET /census-series`` — label counts per as-of, oldest first:
  the composition-over-time series.

DEV ONLY Look-Closer endpoints (``/lc/``, see ``app/lc_store.py``
and ``docs/LC_DEV_NOTES.md``): ``GET /lc/lc-01`` (rollup history
+ delta), ``GET /lc/lc-02`` (evidence/stability/data rows),
``GET /lc/lc-05`` (top-3 move chips), ``GET /lc/lc-07``
(DDA-sidecar volume regime). All are version-gate exempt and
carry the provenance message "LC DEV ONLY — not part of the v1
contract." They are not part of the v1 contract.

Census counts are read-time aggregates over stored rollup rows,
not recomputed statistics: the labels are stored, the endpoints
only count them. Additive changes (new fields, new endpoints)
do not bump the payload contract version; a bump is reserved
for breaking changes to existing fields or endpoints.

Version checking: data endpoints accept an optional ``api_version``
query parameter (the frontend's expected payload contract
version). See ``app/versioning.py`` for strict vs warn behaviour.
"""

import datetime
import sqlite3
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import config, db, store, store_format
from .config import API_VERSION, LABEL_PRIORITY
from .models import ApiResponse, Provenance, VersionWarning
from .versioning import check_version


def _provenance() -> tuple[Provenance, object]:
    """Load the provenance stamp and the usable DB path (or None).

    Returns (provenance, path_or_None). A missing or unreadable
    database is reported in the stamp's message, not raised: the
    caller decides whether that is a 503 (data endpoints) or just
    a stamp with nulls (health).
    """
    path = config.rollup_path()
    if path is None:
        return (
            Provenance(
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
            Provenance(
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
            Provenance(
                source=src,
                message=f"Could not read rollup DB provenance: {exc}",
            ),
            None,
        )
    if prov is None:
        return (
            Provenance(
                source=src,
                message="Rollup DB contains no dyad_status_rollup rows.",
            ),
            path,
        )
    build_id, vintage, computed_at = prov
    return (
        Provenance(
            build_id=build_id,
            vintage=vintage,
            computed_at=computed_at,
            source=src,
        ),
        path,
    )


def _version_gate(
    provenance: Provenance, expected: str | None
) -> tuple[list[VersionWarning], JSONResponse | None]:
    """Apply the version check. Returns (warnings, error_response).

    error_response is None when the request may proceed.
    """
    ok, detail = check_version(expected, config.version_mode())
    if ok:
        warnings = [VersionWarning(**detail)] if detail else []
        return warnings, None
    error = JSONResponse(
        status_code=409,
        content=ApiResponse(
            api_version=API_VERSION,
            provenance=provenance,
            warnings=[],
            data=None,
            error={
                "code": "version_mismatch",
                "message": detail["message"],
                "expected": detail["expected"],
                "served": detail["served"],
            },
        ).model_dump(),
    )
    return [], error


def _db_required(provenance: Provenance, path: object) -> JSONResponse | None:
    """Return a 503 envelope when no usable DB exists, else None."""
    if path is not None:
        return None
    return JSONResponse(
        status_code=503,
        content=ApiResponse(
            api_version=API_VERSION,
            provenance=provenance,
            warnings=[],
            data=None,
            error={
                "code": "db_not_configured",
                "message": provenance.message
                or "No rollup DB configured.",
            },
        ).model_dump(),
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


def _ok(
    provenance: Provenance, warnings: list[VersionWarning], data: object
) -> dict:
    return ApiResponse(
        api_version=API_VERSION,
        provenance=provenance,
        warnings=warnings,
        data=data,
    ).model_dump()


def _fail(
    provenance: Provenance,
    warnings: list[VersionWarning],
    status: int,
    code: str,
    message: str,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=ApiResponse(
            api_version=API_VERSION,
            provenance=provenance,
            warnings=warnings,
            data=None,
            error={"code": code, "message": message},
        ).model_dump(),
    )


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


def create_app() -> FastAPI:
    """Application factory (keeps tests able to build a fresh app)."""
    app = FastAPI(
        title="schwarzschild-backend",
        description=(
            "Thin serving layer over precomputed schwarzschild "
            "analytics products (rollup SQLite). See README for the "
            "payload contract version and the endpoints."
        ),
    )

    @app.exception_handler(config.MirrorShapeError)
    def _mirror_shape_error(request: Request, exc: Exception):
        """MIRROR_SQLITE holding a slim store is a deployment
        error: 503 naming the misconfiguration, never a serve
        of the wrong shape under the mirror's name."""
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc)},
        )

    @app.exception_handler(store_format.StoreFormatError)
    def _store_format_error(request: Request, exc: Exception):
        """A rollup/predictive file in the wrong on-disk format
        is a deployment error, not a data answer: 503 with the
        rebuild instruction, never a silent misread."""
        return JSONResponse(
            status_code=503,
            content={"detail": str(exc)},
        )

    @app.get("/health")
    def health() -> dict:
        provenance, path = _provenance()
        return _ok(
            provenance,
            [],
            {
                "status": "ok",
                "db_configured": path is not None,
            },
        )

    @app.get("/dyad-status", response_model=None)
    def dyad_status(
        iso1: str | None = Query(default=None, min_length=1),
        iso2: str | None = Query(default=None, min_length=1),
        dyads: str | None = Query(
            default=None,
            description="Comma-joined ISO1_ISO2 dyads for the "
                        "bulk form (Scan quick load): one "
                        "response with every requested dyad's "
                        "row plus the codes that have none.",
        ),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, path)
        if missing is not None:
            return missing
        if dyads:
            pairs: list[tuple[str, str]] = []
            for code in dyads.split(","):
                parts = code.strip().split("_")
                if len(parts) != 2 or not all(parts):
                    return _fail(
                        provenance, warnings, 400, "bad_request",
                        f"Malformed dyad code in dyads: {code!r} "
                        "(expected ISO1_ISO2).",
                    )
                pairs.append((parts[0], parts[1]))
            if len(pairs) > 2000:
                return _fail(
                    provenance, warnings, 400, "bad_request",
                    "dyads is capped at 2000 per request.",
                )
            try:
                effective, rows, absent = store.fetch_dyads(
                    path, pairs, as_of)  # type: ignore[arg-type]
            except sqlite3.Error as exc:
                return _fail(
                    provenance, warnings, 503, "db_error",
                    f"Could not read rollup DB: {exc}",
                )
            return _ok(provenance, warnings, {
                "as_of": effective, "rows": rows,
                "missing": absent})
        if not iso1 or not iso2:
            return _fail(
                provenance, warnings, 400, "bad_request",
                "Provide iso1 and iso2, or dyads for the "
                "bulk form.",
            )
        try:
            row = store.fetch_dyad(path, iso1, iso2, as_of)  # type: ignore[arg-type]
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        if row is None:
            return _fail(
                provenance, warnings, 404, "dyad_not_found",
                f"No rollup row for {iso1}_{iso2}"
                + (f" at {as_of}" if as_of else ""),
            )
        return _ok(provenance, warnings, row)

    @app.get("/watchlist", response_model=None)
    def watchlist(
        as_of: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=1000),
        labels: list[str] | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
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
                return _fail(
                    provenance, warnings, 400, "unknown_label",
                    "Unknown label(s): " + ", ".join(unknown)
                    + ". Valid labels: " + ", ".join(LABEL_PRIORITY) + ".",
                )
        missing = _db_required(provenance, path)
        if missing is not None:
            return missing
        try:
            effective, rows = store.fetch_watchlist(
                path, as_of, wanted, limit  # type: ignore[arg-type]
            )
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(
            provenance,
            warnings,
            {"as_of": effective, "count": len(rows), "rows": rows},
        )

    @app.get("/pcs-series", response_model=None)
    def pcs_series(
        iso1: str | None = Query(default=None, min_length=1),
        iso2: str | None = Query(default=None, min_length=1),
        dyads: str | None = Query(
            default=None,
            description="Comma-joined ISO1_ISO2 dyads for the "
                        "bulk form (Scan — Interest quick "
                        "load): one response with every "
                        "requested dyad's series payload "
                        "plus the codes that have none.",
        ),
        basic: bool = Query(
            default=False,
            description="Bulk form only: basic payloads — "
                        "the series without the DDA-derived "
                        "annotations (exc45_support on rows; "
                        "support / realized_45d on the "
                        "predictive rows), the expensive "
                        "layer the quick load never reads.",
        ),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, path)
        if missing is not None:
            return missing
        if dyads:
            pairs: list[tuple[str, str]] = []
            for code in dyads.split(","):
                parts = code.strip().split("_")
                if len(parts) != 2 or not all(parts):
                    return _fail(
                        provenance, warnings, 400, "bad_request",
                        f"Malformed dyad code in dyads: {code!r} "
                        "(expected ISO1_ISO2).",
                    )
                pairs.append((parts[0], parts[1]))
            if len(pairs) > 2000:
                return _fail(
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
                return _fail(
                    provenance, warnings, 503, "db_error",
                    f"Could not read rollup DB: {exc}",
                )
            return _ok(provenance, warnings, {
                "series": series, "missing": absent})
        if not iso1 or not iso2:
            return _fail(
                provenance, warnings, 400, "bad_request",
                "Provide iso1 and iso2, or dyads for the "
                "bulk form.",
            )
        try:
            rows = store.fetch_history(path, iso1, iso2)  # type: ignore[arg-type]
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        if not rows:
            return _fail(
                provenance, warnings, 404, "dyad_not_found",
                f"No rollup history for {iso1}_{iso2}.",
            )
        payload = store.build_series(iso1, iso2, rows, path)  # type: ignore[arg-type]
        predictive_sets = store.fetch_predictive_sets(iso1, iso2)
        if predictive_sets is not None:
            payload["predictive_sets"] = predictive_sets
        return _ok(provenance, warnings, payload)

    @app.get("/census", response_model=None)
    def census(
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, path)
        if missing is not None:
            return missing
        try:
            effective, counts, total = store.fetch_census(
                path, as_of  # type: ignore[arg-type]
            )
            cooling = store.fetch_census_cooling(
                path, effective  # type: ignore[arg-type]
            )
        except sqlite3.Error as exc:
            return _fail(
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

    @app.get("/census-series", response_model=None)
    def census_series(
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, path)
        if missing is not None:
            return missing
        try:
            rows = store.fetch_census_series(path)  # type: ignore[arg-type]
        except sqlite3.Error as exc:
            return _fail(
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

    # ------------------------------------------------------------------
    # DEV ONLY — DDA sidecar endpoints (dev/dda-sidecar branch).
    # NOT part of the v1 contract: do not build frontend features on
    # these paths, do not document them as contract, and do not
    # promote them without the formalization step (VET_DDA_NEEDS.md
    # Part C). They exist to measure the spike shapes (Part D):
    # query plans, latencies, payload sizes, index requirements.
    # They read the DDA database — the slim event store's dda
    # table when EVENT_DETAIL_SQLITE is configured and present,
    # else the DDA sidecar (DDA_SQLITE); config.dda_db resolves
    # it (Dan, 2026-11-30) — plus the CAMEO sets
    # (DDA_SETS_JSON); either unset means 503, same discipline as
    # the v1 data endpoints. Daily set shares are computed here
    # (see dev_dda_store) — a dev decision, flagged for
    # formalization, not a v1 rule.
    # ------------------------------------------------------------------
    from . import dev_dda_store

    def _dev_provenance() -> tuple[Provenance, object, object, object]:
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
                Provenance(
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
                Provenance(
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
            Provenance(
                source="dda_sidecar",
                message="DEV ONLY — not part of the v1 contract."
                + _dda_served_note(source, fell_back),
            ),
            dda,
            sets_p,
            simplexes_p,
        )

    @app.get("/dev/dda-daily", response_model=None)
    def dev_dda_daily(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        window: int = Query(default=60, ge=1, le=365),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, dda, sets_p, simplexes_p = _dev_provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, dda)
        if missing is not None:
            return missing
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(
            provenance,
            warnings,
            {**header, "sidecar": meta, "rows": rows},
        )

    @app.get("/dev/dda-codes", response_model=None)
    def dev_dda_codes(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        window: int = Query(default=60, ge=1, le=365),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, dda, sets_p, simplexes_p = _dev_provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, dda)
        if missing is not None:
            return missing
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(
            provenance,
            warnings,
            {**header, "sidecar": meta, "rows": rows},
        )

    @app.get("/dev/dda-joint", response_model=None)
    def dev_dda_joint(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        window: int = Query(default=60, ge=1, le=365),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        # DEV ONLY: daily joint compositions (simplex extension,
        # Dan 2026-10-28). Reads simplex VALUES via
        # DDA_SIMPLEXES_JSON — the first endpoint to do so; the
        # daily/codes endpoints use that file as a code list only.
        provenance, dda, sets_p, simplexes_p = _dev_provenance()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        missing = _db_required(provenance, dda)
        if missing is not None:
            return missing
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(
            provenance,
            warnings,
            {**header, "sidecar": meta, "rows": rows},
        )

    @app.get("/dev/country-aggregates", response_model=None)
    def dev_country_aggregates(
        as_of: str | None = Query(default=None),
        dyads: str | None = Query(
            default=None,
            description="Comma-joined ISO1_ISO2 dyads to scope "
                        "the fold to (Scan context map).",
        ),
        view: str = Query(
            default="involvement",
            description="Which country slot(s) a counted dyad "
                        "feeds: involvement | targets | sources.",
        ),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        # DEV ONLY: per-country rollup aggregates + country
        # polygons for the Context choropleth (Dan, 2026-11-03:
        # week-over-week volume change, log10 volume, p75
        # temperature, sufficient-only modal label,
        # share_flagged). Needs the rollup AND a geometry
        # source; either unset means 503, same discipline
        # as the other dev endpoints. Same version gate.
        # The geometry source resolves through
        # config.geometry_db (Dan, 2026-12-02): the slim
        # event store preferred — it carries
        # gdelt_codes_country whole — the poc_base mirror
        # as fallback, including when a slim store's
        # country table supplies no polygons.
        # Scoped mode (Scan context map, 2026-11-13): `dyads`
        # restricts the fold to the given dyads in BOTH slices
        # and `view` picks the fed slot(s); rows also carry
        # n_flagged and pill_p60 (the predictive summary's
        # exc45_max at the effective as-of, when configured).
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
            provenance = Provenance(
                source="dev",
                message="DEV ONLY — not part of the v1 contract. "
                f"Missing configuration: {', '.join(missing)}.",
            )
            warnings, error = _version_gate(provenance, api_version)
            if error is not None:
                return error
            return _fail(
                provenance, warnings, 503, "db_missing",
                f"Missing configuration: {', '.join(missing)}.",
            )
        provenance = Provenance(
            source="dev",
            message="DEV ONLY — not part of the v1 contract.",
        )
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if view not in ("involvement", "targets", "sources"):
            return _fail(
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
                    return _fail(
                        provenance, warnings, 400, "bad_dyads",
                        f"Malformed dyad: {token!r} "
                        "(expected ISO1_ISO2).",
                    )
                dyad_set.add((parts[0], parts[1]))
        if not rollup.exists() or not geometry.exists():
            return _fail(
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup or geometry store: {exc}",
            )
        served = data.get("geometry_source", geo_source)
        provenance = Provenance(
            source="dev",
            message="DEV ONLY — not part of the v1 contract."
            + _geometry_served_note(
                served, geo_fell_back or served != geo_source),
        )
        return _ok(provenance, warnings, data)

    @app.get("/dev/event-detail", response_model=None)
    def dev_event_detail(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        # DEV ONLY: event-level aggregates for one dyad
        # (Event detail page, Dan 2026-11-16): map points,
        # ADM1 counts, named actors, sectors, tone, outlets,
        # actor compositions, subtype rollup and CAMEO set
        # shares over the 7/28 days ending at the as-of.
        # Served from the slim event store when
        # EVENT_DETAIL_SQLITE is configured and present, else
        # from the poc_base mirror (Dan, 2026-11-30 — see
        # _event_detail_db); the provenance names which. Needs
        # a database AND the simplexes file (the Lund crosswalk
        # the rest of the backend serves); either unset means
        # 503, same discipline as the other dev endpoints. The
        # set shares additionally read DDA_SETS_JSON when it is
        # configured — without it (or with an unreadable
        # file) only that block degrades to null; the page
        # shows a note. Same version gate.
        from . import event_detail_store

        db, source, fell_back = _event_detail_db()
        simplexes_p = config.dda_simplexes_path()
        if db is None or simplexes_p is None:
            missing = []
            if db is None:
                missing += ["EVENT_DETAIL_SQLITE", "MIRROR_SQLITE"]
            if simplexes_p is None:
                missing.append("DDA_SIMPLEXES_JSON")
            provenance = Provenance(
                source="dev",
                message="DEV ONLY — not part of the v1 contract. "
                f"Missing configuration: {', '.join(missing)}.",
            )
            warnings, error = _version_gate(provenance, api_version)
            if error is not None:
                return error
            return _fail(
                provenance, warnings, 503, "db_missing",
                f"Missing configuration: {', '.join(missing)}.",
            )
        provenance = Provenance(
            source="dev",
            message="DEV ONLY — not part of the v1 contract. "
            + _event_detail_served_note(source, fell_back),
        )
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if not db.exists() or not simplexes_p.exists():
            return _fail(
                provenance, warnings, 503, "db_missing",
                "Configured event-detail database or simplexes "
                "file not found.",
            )
        try:
            conn = event_detail_store.connect(db)
            try:
                simplexes = dev_dda_store.load_simplexes(simplexes_p)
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
            return _fail(
                provenance, warnings, 503,
                "event_detail_limit", str(exc),
            )
        except (sqlite3.Error, OSError, ValueError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read event detail database: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/dev/event-detail/group", response_model=None)
    def dev_event_detail_group(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        window: str = Query(..., pattern="^(7|28)$"),
        kind: str = Query(
            ...,
            pattern="^(geo|region|actor_source|actor_target|"
                    "pair|outlet|subtype|set|state|tone_bin)$"),
        key: str = Query(..., min_length=1),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        # DEV ONLY: CAMEO-level drill-down for one group on
        # the Event detail page (Dan, 2026-11-16) — the
        # group's events in the window counted per CAMEO
        # code with first/last observed dates; counts and
        # dates only. Same database + simplexes gate as
        # /dev/event-detail (slim store preferred, mirror
        # fallback); kind=set additionally needs
        # DDA_SETS_JSON. A malformed key is a 400.
        from . import event_detail_store

        db, source, fell_back = _event_detail_db()
        simplexes_p = config.dda_simplexes_path()
        if db is None or simplexes_p is None:
            missing = []
            if db is None:
                missing += ["EVENT_DETAIL_SQLITE", "MIRROR_SQLITE"]
            if simplexes_p is None:
                missing.append("DDA_SIMPLEXES_JSON")
            provenance = Provenance(
                source="dev",
                message="DEV ONLY — not part of the v1 contract. "
                f"Missing configuration: {', '.join(missing)}.",
            )
            warnings, error = _version_gate(provenance, api_version)
            if error is not None:
                return error
            return _fail(
                provenance, warnings, 503, "db_missing",
                f"Missing configuration: {', '.join(missing)}.",
            )
        provenance = Provenance(
            source="dev",
            message="DEV ONLY — not part of the v1 contract. "
            + _event_detail_served_note(source, fell_back),
        )
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if not db.exists() or not simplexes_p.exists():
            return _fail(
                provenance, warnings, 503, "db_missing",
                "Configured event-detail database or simplexes "
                "file not found.",
            )
        try:
            conn = event_detail_store.connect(db)
            try:
                simplexes = dev_dda_store.load_simplexes(simplexes_p)
                sets = None
                sets_p = config.dda_sets_path()
                if sets_p is not None and sets_p.exists():
                    try:
                        sets = dev_dda_store.load_sets(sets_p)
                    except (OSError, ValueError):
                        sets = None
                if kind == "set" and sets is None:
                    return _fail(
                        provenance, warnings, 503, "sets_missing",
                        "CAMEO set membership is not configured "
                        "(DDA_SETS_JSON).",
                    )
                try:
                    labels = event_detail_store.cameo_labels(
                        simplexes_p)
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
            return _fail(
                provenance, warnings, 503,
                "event_detail_limit", str(exc),
            )
        except ValueError as exc:
            return _fail(
                provenance, warnings, 400, "bad_request",
                str(exc),
            )
        except (sqlite3.Error, OSError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read event detail database: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/dev/health", response_model=None)
    def dev_health(
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        # DEV ONLY: overall system health for the Context page
        # (Dan, 2026-11-03, as reviewed: rollup / DDA /
        # poc_base subsections + cross-store block + trend
        # series + provenance header). Needs all three stores
        # AS SERVED (revised 2026-12-22, Dan): the rollup via
        # config.rollup_path (SQLite or DuckDB var), the DDA
        # via config.dda_db (slim event store preferred,
        # sidecar fallback) and the events via
        # _event_detail_db (slim preferred, mirror fallback),
        # so a slim-only deployment serves health instead of
        # 503ing on the unset sidecar/mirror vars. Any source
        # unconfigured means 503, same discipline as the other
        # dev endpoints. Same version gate. A store with no
        # data at or before the as-of yields a no_data block,
        # not a 404 — the section renders what exists.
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
            provenance = Provenance(
                source="dev",
                message="DEV ONLY — not part of the v1 contract. "
                f"Missing configuration: {', '.join(missing)}.",
            )
            warnings, error = _version_gate(provenance, api_version)
            if error is not None:
                return error
            return _fail(
                provenance, warnings, 503, "db_missing",
                f"Missing configuration: {', '.join(missing)}.",
            )
        provenance = Provenance(
            source="dev",
            message="DEV ONLY — not part of the v1 contract.",
        )
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if not rollup.exists() or not dda.exists() \
                or not events.exists():
            return _fail(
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup, DDA, or event store: {exc}",
            )
        return _ok(provenance, warnings, data)

    # ------------------------------------------------------------------
    # DEV ONLY — Look-Closer endpoints (Waves 1-2, /lc/ prefix).
    # NOT part of the v1 contract: do not build frontend features
    # on these paths as contract, and do not promote them without
    # the formalization step. Every envelope's provenance message
    # is exactly "LC DEV ONLY — not part of the v1 contract."
    # Version gate: /lc/ endpoints apply the SAME gate as /dev/
    # (Dan, 2026-10-30, flag 1: flip to match /dev/ for now — the
    # original brief's premise that /dev/ is exempt was wrong, and
    # versioning questions are deferred until the fast
    # feedback/dev cycle ends). A mismatched api_version 409s in
    # strict mode and warns in warn mode, exactly as on /dev/.
    # LC-07 effective as-of (Dan, 2026-10-30, flag 3): when the
    # dyad has a rollup row at or before the requested as-of, the
    # rollup's latest such as-of is the effective as-of for LC-07
    # too, so all four figures describe the same day. When the
    # dyad has no rollup row (DDA-only dev fixture, or rollup
    # unavailable), LC-07 falls back to the /dev/ DDA pattern
    # (requested verbatim, or latest DDA date when omitted) —
    # the other figures are empty for such a dyad in any case.
    # LC-01/02/05 read the rollup (ROLLUP_SQLITE); LC-07 reads
    # the DDA sidecar (DDA_SQLITE) plus the mapped code list
    # (DDA_SIMPLEXES_JSON). Wave 2: LC-06 reads the DDA sidecar
    # plus the simplex list (DDA_SIMPLEXES_JSON) with the same
    # rollup-effective-as-of fallback as LC-07; LC-08 and
    # LC-09 read the rollup only. Missing config means 503, same
    # discipline as the v1 data endpoints. Unknown dyads return
    # 200 with empty rows/nulls, never 404.
    # ------------------------------------------------------------------
    from . import lc_store

    def _lc_rollup() -> tuple[Provenance, object]:
        """Rollup path + LC provenance (message exactly LC_DEV)."""
        path = config.rollup_path()
        if path is None or not path.exists():
            return (
                Provenance(
                    source="rollup_sqlite",
                    message=lc_store.LC_PROVENANCE_MESSAGE,
                ),
                None,
            )
        try:
            prov = store.fetch_provenance(path)
        except sqlite3.Error:
            return (
                Provenance(
                    source="rollup_sqlite",
                    message=lc_store.LC_PROVENANCE_MESSAGE,
                ),
                None,
            )
        if prov is None:
            return (
                Provenance(
                    source="rollup_sqlite",
                    message=lc_store.LC_PROVENANCE_MESSAGE,
                ),
                path,
            )
        build_id, vintage, computed_at = prov
        return (
            Provenance(
                build_id=build_id,
                vintage=vintage,
                computed_at=computed_at,
                source="rollup_sqlite",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            path,
        )

    def _lc_dda() -> tuple[Provenance, object, object]:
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
                Provenance(
                    source="dda_sidecar",
                    message=lc_store.LC_PROVENANCE_MESSAGE,
                ),
                None,
                None,
            )
        if not dda.exists() or not simplexes_p.exists():
            return (
                Provenance(
                    source="dda_sidecar",
                    message=lc_store.LC_PROVENANCE_MESSAGE,
                ),
                None,
                None,
            )
        return (
            Provenance(
                source="dda_sidecar",
                message=lc_store.LC_PROVENANCE_MESSAGE,
            ),
            dda,
            simplexes_p,
        )

    def _lc_missing(
        provenance: Provenance, detail: str
    ) -> JSONResponse:
        """503 envelope: provenance message stays exactly LC_DEV;
        the missing-config detail lives in the error message."""
        return JSONResponse(
            status_code=503,
            content=ApiResponse(
                api_version=API_VERSION,
                provenance=provenance,
                warnings=[],
                data=None,
                error={"code": "db_not_configured", "message": detail},
            ).model_dump(),
        )

    @app.get("/lc/lc-01", response_model=None)
    def lc_01(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _lc_rollup()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if path is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable rollup DB: set ROLLUP_SQLITE "
                "to a rollup_poc_base.sqlite path.",
            )
        try:
            conn = lc_store.connect(path)  # type: ignore[arg-type]
            try:
                data = lc_store.fetch_lc01(conn, iso1, iso2, as_of)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/lc-02", response_model=None)
    def lc_02(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _lc_rollup()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if path is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable rollup DB: set ROLLUP_SQLITE "
                "to a rollup_poc_base.sqlite path.",
            )
        try:
            conn = lc_store.connect(path)  # type: ignore[arg-type]
            try:
                data = lc_store.fetch_lc02(conn, iso1, iso2, as_of)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/lc-05", response_model=None)
    def lc_05(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _lc_rollup()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if path is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable rollup DB: set ROLLUP_SQLITE "
                "to a rollup_poc_base.sqlite path.",
            )
        try:
            conn = lc_store.connect(path)  # type: ignore[arg-type]
            try:
                data = lc_store.fetch_lc05(conn, iso1, iso2, as_of)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/lc-07", response_model=None)
    def lc_07(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if dda is None or simplexes_p is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable DDA sidecar: set DDA_SQLITE "
                "and DDA_SIMPLEXES_JSON (mapped code list).",
            )
        # Effective as-of consistency (flag 3): if the dyad has a
        # rollup row at or before the requested as-of, that
        # rollup date is the effective as-of for LC-07 too.
        # Otherwise fall back to the /dev/ DDA pattern (requested
        # verbatim, or latest DDA date when omitted).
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
                # LC-07's data is the DDA pair's, not the
                # rollup's — the rollup only pins the effective
                # date, and this route's standing contract is
                # to fall back when it is unusable (a wrong-
                # format rollup included; every rollup-serving
                # endpoint still refuses it loudly).
                effective = None
        call_as_of = effective if effective is not None else as_of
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/lc-06", response_model=None)
    def lc_06(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if dda is None or simplexes_p is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable DDA sidecar: set DDA_SQLITE "
                "and DDA_SIMPLEXES_JSON (simplex list).",
            )
        # Same effective-as-of discipline as LC-07 (flag 3),
        # including its fallback on an unusable rollup.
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
        call_as_of = effective if effective is not None else as_of
        try:
            conn = lc_store.connect(dda)  # type: ignore[arg-type]
            try:
                simplexes = dev_dda_store.load_simplexes(simplexes_p)  # type: ignore[arg-type]
                data = lc_store.fetch_lc06(
                    conn, simplexes, iso1, iso2, call_as_of)
            finally:
                conn.close()
        except (sqlite3.Error, OSError, ValueError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/lc-08", response_model=None)
    def lc_08(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _lc_rollup()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if path is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable rollup DB: set ROLLUP_SQLITE "
                "to a rollup_poc_base.sqlite path.",
            )
        try:
            conn = lc_store.connect(path)  # type: ignore[arg-type]
            try:
                data = lc_store.fetch_lc08(conn, iso1, iso2, as_of)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/lc-09", response_model=None)
    def lc_09(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        provenance, path = _lc_rollup()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if path is None:
            return _lc_missing(
                provenance,
                "LC DEV ONLY — no usable rollup DB: set ROLLUP_SQLITE "
                "to a rollup_poc_base.sqlite path.",
            )
        try:
            conn = lc_store.connect(path)  # type: ignore[arg-type]
            try:
                data = lc_store.fetch_lc09(conn, iso1, iso2, as_of)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read rollup DB: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/lc/hybrid", response_model=None)
    def lc_hybrid(
        iso1: str = Query(..., min_length=1),
        iso2: str = Query(..., min_length=1),
        as_of: str | None = Query(default=None),
        model: str = Query(default="F2"),
        half_life: float = Query(default=7.0),
        w_cap: float = Query(default=0.0),
        w_alpha: float = Query(default=1.0),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        # Hybrid forecast (O1 default: F2, 60-day, multi-origin)
        # over the sequential-Bayesian trend of the DDA daily
        # joints (Dan, 2026-11-03: half-life 7d, cap 0 = uncapped,
        # exponent 1 defaults; R&D page exposes all three).
        # Model selectable (R&D page, 2026-11-03 feedback):
        # F0p/F0m/F1/F2; F3 excluded — no uniqueness series to
        # gate on. Same LC_DEV provenance and version gate as
        # the other /lc/ endpoints; needs the DDA sidecar plus
        # the simplex list, and the rollup only for the
        # effective-as-of rule (LC-07 fallback applies without
        # it). Unknown dyads and short histories return 200
        # with a status payload, never 404.
        from . import hybrid_forecast, hybrid_store

        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if model not in hybrid_forecast.HYBRID_MODELS:
            return _fail(
                provenance, warnings, 400, "bad_model",
                f"Unknown hybrid model {model!r}; expected one of "
                f"{', '.join(hybrid_forecast.HYBRID_MODELS)}.",
            )
        if half_life <= 0:
            return _fail(
                provenance, warnings, 400, "bad_trend",
                "half_life must be positive.",
            )
        if w_cap < 0:
            return _fail(
                provenance, warnings, 400, "bad_trend",
                "w_cap must be non-negative (0 = uncapped).",
            )
        if w_alpha < 0:
            return _fail(
                provenance, warnings, 400, "bad_trend",
                "w_alpha must be non-negative.",
            )
        if dda is None or simplexes_p is None:
            return _lc_missing(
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
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.post("/dev/poc-pipeline", response_model=None)
    async def poc_pipeline_endpoint(
        request: Request,
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        # PoC analytics pipeline for the R&D page (2026-11-17):
        # the original PoC dashboard's Lund-state figures
        # (trends, forecast ladder, anomaly + temperature,
        # TF-IDF) computed by app/poc_pipeline from the DDA
        # sidecar — the same source as the other /lc and /dev
        # endpoints. The request body IS the PoC POST body
        # (the poc_app contract); a "setshare" key is accepted
        # and ignored (set-share figures excluded by Dan,
        # 2026-11-17 — the vetted versions live in Dig/Vet).
        from . import poc_pipeline

        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if dda is None or simplexes_p is None:
            return _lc_missing(
                provenance,
                "POC PIPELINE — no usable DDA sidecar: set "
                "DDA_SQLITE and DDA_SIMPLEXES_JSON.",
            )
        try:
            body = await request.json()
        except ValueError:
            return _fail(provenance, warnings, 400, "bad_body",
                         "Request body must be a JSON object.")
        if not isinstance(body, dict):
            return _fail(provenance, warnings, 400, "bad_body",
                         "Request body must be a JSON object.")
        dyad_id = str(body.get("dyad_id") or "")
        parts = dyad_id.split("_")
        timeframe = body.get("timeframe") or {}
        start = str(timeframe.get("start") or "")
        end = str(timeframe.get("end") or "")
        if len(parts) != 2 or not all(parts) or not start or not end:
            return _fail(
                provenance, warnings, 400, "bad_body",
                "Body needs dyad_id 'ISO1_ISO2' and timeframe "
                "{start, end}.")
        iso1, iso2 = parts
        try:
            conn = lc_store.connect(dda)  # type: ignore[arg-type]
            try:
                simplexes = dev_dda_store.load_simplexes(
                    simplexes_p)  # type: ignore[arg-type]
                crosswalk = poc_pipeline.crosswalk_from_simplexes(
                    simplexes)
                records = poc_pipeline.load_records(
                    conn, iso1, iso2, start, end)
                corpus = None
                if (body.get("tfidf") or {}).get("enabled"):
                    corpus = poc_pipeline.load_corpus(
                        conn, iso1, iso2, start, end)
                volume = poc_pipeline.load_daily_volume(
                    conn, iso1, iso2, start, end)
                data = poc_pipeline.run_pipeline(
                    body, records, corpus, crosswalk, volume)
            finally:
                conn.close()
        except (ValueError, TypeError) as exc:
            return _fail(provenance, warnings, 400, "bad_config",
                         str(exc))
        except (sqlite3.Error, OSError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/dev/poc-extent", response_model=None)
    async def poc_extent_endpoint(
        iso1: str = Query(...),
        iso2: str = Query(...),
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        # The dyad's record extent in the DDA sidecar, for the
        # R&D page's timeframe defaults/clamps (2026-11-18):
        # the PoC pipeline cold-starts at the requested start,
        # so a start before the first record leaves the series
        # idling at the prior and the anomaly scores spike when
        # data begins. The page defaults its start to the first
        # record date and warns when a picked start precedes it.
        from . import poc_pipeline

        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if dda is None or simplexes_p is None:
            return _lc_missing(
                provenance,
                "POC EXTENT — no usable DDA sidecar: set "
                "DDA_SQLITE and DDA_SIMPLEXES_JSON.",
            )
        try:
            conn = lc_store.connect(dda)
            try:
                data = poc_pipeline.record_extent(conn, iso1, iso2)
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        data = {"dyad": f"{iso1}_{iso2}", **data}
        return _ok(provenance, warnings, data)

    @app.get("/dev/frame-extent", response_model=None)
    async def frame_extent_endpoint(
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        # The whole DDA sidecar's record extent (2026-11-19):
        # the frontend seeds its default as-of from `last`
        # (Dan: the default as-of is the most recent date
        # available in the sidecar), replacing the hardcoded
        # snapshot date. Same gating/missing-sidecar handling
        # as /dev/poc-extent.
        from . import poc_pipeline

        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        if dda is None or simplexes_p is None:
            return _lc_missing(
                provenance,
                "FRAME EXTENT — no usable DDA sidecar: set "
                "DDA_SQLITE and DDA_SIMPLEXES_JSON.",
            )
        try:
            conn = lc_store.connect(dda)
            try:
                data = poc_pipeline.frame_extent(conn)
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar: {exc}",
            )
        return _ok(provenance, warnings, data)

    @app.get("/dev/anchors", response_model=None)
    async def anchors_endpoint(
        iso1: str = Query(...),
        iso2: str = Query(...),
        start: str | None = Query(default=None),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        # Reference anchors for the R&D forecast spectrum
        # (2026-11-25): the simplex-hull diagnostic's
        # population references (population mix, typical
        # dyad, random dyad-day) plus the dyad's own trait,
        # computed by app/anchors from the DDA sidecar (the
        # mixes) and the rollup (the sufficient stratum).
        # Descriptive references only — how atypical a
        # composition is against a chosen population, never
        # a forecast uncertainty statement. Optional start /
        # as_of bound every referent to a date window, so
        # the references can describe the analyst's selected
        # timeframe instead of the full span.
        from . import anchors

        provenance, dda, simplexes_p = _lc_dda()
        warnings, error = _version_gate(provenance, api_version)
        if error is not None:
            return error
        for param, value in (("start", start),
                             ("as_of", as_of)):
            if value is not None:
                try:
                    datetime.date.fromisoformat(value)
                except ValueError:
                    return _fail(
                        provenance, warnings, 400,
                        f"bad_{param}",
                        f"{param} must be an ISO date "
                        f"(YYYY-MM-DD), got {value!r}.",
                    )
        _, rollup = _lc_rollup()
        if dda is None or simplexes_p is None or rollup is None:
            return _lc_missing(
                provenance,
                "ANCHORS — no usable DDA sidecar or rollup DB: "
                "set DDA_SQLITE, DDA_SIMPLEXES_JSON and "
                "ROLLUP_SQLITE.",
            )
        try:
            data = anchors.build_payload(
                dda, rollup, simplexes_p, iso1, iso2,  # type: ignore[arg-type]
                start=start, as_of=as_of)
        except (sqlite3.Error, OSError) as exc:
            return _fail(
                provenance, warnings, 503, "db_error",
                f"Could not read DDA sidecar or rollup DB: {exc}",
            )
        return _ok(provenance, warnings, data)

    return app


app = create_app()
