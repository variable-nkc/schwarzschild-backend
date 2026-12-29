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

This module is the HTTP transport only: parse the query
parameters, call the transport-neutral operation in
``app/service.py``, and map a ``ServiceError`` to its status.
All operation semantics live in the service layer, shared with
the in-process connector (``app/local_connector.py``) — see
``docs/STANDALONE_TRANSPORT_DESIGN.md``.
"""

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import config, service, store_format


def _serve(fn, *args, **kwargs) -> JSONResponse | dict:
    """Run one service operation as an HTTP response: the
    envelope dict on success, a JSONResponse carrying the
    ServiceError's status and error envelope on failure."""
    try:
        return fn(*args, **kwargs)
    except service.ServiceError as exc:
        return JSONResponse(
            status_code=exc.status, content=exc.envelope()
        )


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
        return _serve(service.health)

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
        return _serve(
            service.dyad_status, iso1, iso2, dyads, as_of,
            api_version,
        )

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
        return _serve(
            service.watchlist, as_of, limit, labels, api_version,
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
        return _serve(
            service.pcs_series, iso1, iso2, dyads, basic,
            api_version,
        )

    @app.get("/census", response_model=None)
    def census(
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        return _serve(service.census, as_of, api_version)

    @app.get("/census-series", response_model=None)
    def census_series(
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        return _serve(service.census_series, api_version)

    # ------------------------------------------------------------------
    # DEV ONLY — DDA sidecar endpoints. NOT part of the v1
    # contract (see app/service.py for the operations).
    # ------------------------------------------------------------------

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
        return _serve(
            service.dda_daily, iso1, iso2, as_of, window,
            api_version,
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
        return _serve(
            service.dda_codes, iso1, iso2, as_of, window,
            api_version,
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
        return _serve(
            service.dda_joint, iso1, iso2, as_of, window,
            api_version,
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
        return _serve(
            service.country_aggregates, as_of, dyads, view,
            api_version,
        )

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
        return _serve(
            service.event_detail, iso1, iso2, as_of, api_version,
        )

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
        return _serve(
            service.event_detail_group, iso1, iso2, window, kind,
            key, as_of, api_version,
        )

    @app.get("/dev/health", response_model=None)
    def dev_health(
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(
            default=None,
            description="Expected payload contract version.",
        ),
    ) -> JSONResponse | dict:
        return _serve(service.dev_health, as_of, api_version)

    # ------------------------------------------------------------------
    # DEV ONLY — Look-Closer endpoints (/lc/). NOT part of the
    # v1 contract (see app/service.py for the operations).
    # ------------------------------------------------------------------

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
        return _serve(service.lc_01, iso1, iso2, as_of, api_version)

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
        return _serve(service.lc_02, iso1, iso2, as_of, api_version)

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
        return _serve(service.lc_05, iso1, iso2, as_of, api_version)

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
        return _serve(service.lc_07, iso1, iso2, as_of, api_version)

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
        return _serve(service.lc_06, iso1, iso2, as_of, api_version)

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
        return _serve(service.lc_08, iso1, iso2, as_of, api_version)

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
        return _serve(service.lc_09, iso1, iso2, as_of, api_version)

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
        return _serve(
            service.lc_hybrid, iso1, iso2, as_of, model,
            half_life, w_cap, w_alpha, api_version,
        )

    @app.post("/dev/poc-pipeline", response_model=None)
    async def poc_pipeline_endpoint(
        request: Request,
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        # The body parse is transport-shaped and stays here:
        # an unparseable body is handed to the service layer as
        # None, which it maps to the same bad_body failure as a
        # non-object body — the routes' single error for both.
        try:
            body = await request.json()
        except ValueError:
            body = None
        return _serve(service.poc_pipeline, body, api_version)

    @app.get("/dev/poc-extent", response_model=None)
    async def poc_extent_endpoint(
        iso1: str = Query(...),
        iso2: str = Query(...),
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        return _serve(service.poc_extent, iso1, iso2, api_version)

    @app.get("/dev/frame-extent", response_model=None)
    async def frame_extent_endpoint(
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        return _serve(service.frame_extent, api_version)

    @app.get("/dev/anchors", response_model=None)
    async def anchors_endpoint(
        iso1: str = Query(...),
        iso2: str = Query(...),
        start: str | None = Query(default=None),
        as_of: str | None = Query(default=None),
        api_version: str | None = Query(default=None),
    ) -> JSONResponse | dict:
        return _serve(
            service.anchors, iso1, iso2, start, as_of,
            api_version,
        )

    return app


app = create_app()
