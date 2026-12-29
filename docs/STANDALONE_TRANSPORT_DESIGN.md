# Standalone in-process transport — design note

**Status:** BUILT 2026-12-29 (Dan commissioned the build the same day, as
spec'ed, available in all modes, all currently supported features) on
branch `feat/standalone-transport` in both repos — backend: service-layer
extraction (Phase 0), `LocalConnector`, transport A/B battery, packaging;
frontend: `LocalClient`, `BACKEND_TRANSPORT` selection, tests. Suite
results and the one design amendment (the installed package name, §6) are
recorded in the build report in the main chat, 2026-12-29. Merging the
branches is Dan's call. The four questions in §9 were resolved by the
commission: local mode is available in all modes (Q2), the surface is all
25 operations (Q4), development discovery is `BACKEND_LOCAL_PATH` as
proposed (Q1), and Q3 was overtaken by the §6 amendment.

**Code state this note is written against:** backend `dev/v01-demo` @
`ec92c3b`, frontend `dev/v01-demo` @ `a4cf267`. Line counts and inventories
below were read from those trees on 2026-12-29.

## 1. Requirement

A potential migration target is a per-user standalone instance: downloaded
and run directly from the user's desktop, with all resources (the app and
the data stores) mirrored locally. One user, one machine, one session.

In that topology the HTTP hop between the Streamlit frontend and the
FastAPI backend buys nothing — no second machine, no second user, no
independent scaling — while costing a second process to install, start,
and keep in version sync. This note designs the alternative Dan proposed
on 2026-12-21: the frontend wired directly to the backend's data/analytics
methods in-process, through connectors native to the backend codebase,
with the hosted HTTP API remaining a fully supported transport for the
shared/demo deployment.

## 2. Terminology

Dan's word for the new components is **connectors** (nonhosted connectors).
In standard vocabulary the mechanism is an *in-process transport*: the
frontend's client calls the backend's operations as ordinary Python
function calls instead of HTTP requests. This note uses "connector" for
the backend-side component, per Dan's framing, and "transport" for the
choice as a whole (HTTP vs local). The important property, either way:
the query protocol is not *nearly* identical across transports, it is
*literally* identical, because both transports call the same functions
and return the same envelope (§4.1).

## 3. Why this is a transport swap, not a rewrite (current-state facts)

- **The analytics layer is already a library.** The store modules —
  `app/store.py`, `lc_store.py`, `event_detail_store.py`,
  `dev_dda_store.py`, `health_store.py`, `country_store.py`,
  `hybrid_store.py`, `anchors.py`, `poc_pipeline.py` — are plain
  dict-in/dict-out Python. None of them imports FastAPI or pydantic.
- **Everything transport-specific lives in one file.** `app/main.py`
  (1,984 lines, 25 routes) does only: build provenance, run the version
  gate, check the required DB is configured, validate parameters, call a
  store function, translate the outcome (a row / `None` / `sqlite3.Error`)
  into the response envelope or an error status.
- **The frontend already funnels through one seam.** Every view consumes
  `wireframe/client.py`'s `BackendClient` and its `ApiResult`
  (data + provenance + warnings) and branches on its exception types
  (`BackendError`, `VersionMismatchError`, `DyadNotFoundError`,
  `BackendUnavailableError`). No view touches HTTP itself.
- **The version already versions the contract, not the wire.**
  `app/versioning.py`: `api_version` "is bumped only when a response
  shape changes in a breaking way… A frontend-only change or a backend
  change that leaves payload shapes untouched does not bump it." Dan's
  proposed versioning rule for the direct wiring (§5) is this rule,
  restated transport-neutrally — no new policy is needed.
- **Engines carry over unchanged.** Store access goes through
  `app/db.py` / `app/config.py`, which pick SQLite vs DuckDB per store
  from the environment. In-process, the same code runs in the frontend's
  process; mixed configurations (DuckDB rollup/predictive + SQLite event
  stores) work exactly as they do hosted.
- **Precedent inside the frontend:** the Research & Dev page already runs
  PoC pipeline figures in-process (pandas/numpy), so in-process compute
  in the Streamlit process is not a new pattern for this codebase.

## 4. Design

### 4.1 Extract a transport-neutral service layer (backend)

New module `app/service.py`: one function per operation, taking the
operation's inputs as already-parsed Python values and returning the
payload dict. The shared route helpers move with it — provenance
construction, the configured-DB check, and envelope assembly — so an
operation's full semantics (data, provenance, warnings) live in exactly
one place.

Each service function either returns its payload or raises a typed
`ServiceError` (§4.2). The store modules keep their current conventions
(`None` for not-found, `sqlite3.Error` propagating); the *service* layer
does the translation the routes do today, in the same place for both
transports.

`app/main.py` then becomes the HTTP adapter: parse query parameters →
call the service function → map `ServiceError` to its HTTP status and
error body. This refactor is behaviour-preserving and is verified as
such (§7) before any local transport exists.

### 4.2 Typed service errors

Today's error semantics are implicit in the routes' control flow. The
extraction makes them explicit — one exception type carrying the same
`code` strings the HTTP error bodies already use:

| Service outcome | HTTP today | `LocalClient` raises |
|---|---|---|
| `dyad_not_found` | 404 | `DyadNotFoundError` |
| `bad_request` | 400 | `BackendError` |
| DB not configured / `db_error` | 503 | `BackendUnavailableError` |
| `version_mismatch` (strict) | 409 | `VersionMismatchError` |
| `version_mismatch` (warn) | 200 + warning | warning in `ApiResult.warnings` |

The right-hand column is not a new mapping: it is what `BackendClient`
already derives from the HTTP responses, so the views see identical
exceptions and warnings under either transport.

### 4.3 The connector (backend)

New module `app/local_connector.py`: a `LocalConnector` class with one
method per operation, mirroring the `BackendClient` method surface
(`dyad_status`, `dyad_status_bulk`, `watchlist`, `pcs_series`, …,
`poc_pipeline`). Each method calls the service function and returns the
full envelope dict — the same dict the HTTP route serialises as its
response body. The connector holds no logic of its own: no queries, no
envelope assembly, no error policy. It is the in-process endpoint of the
transport, nothing more.

### 4.4 The local client (frontend)

`wireframe/client.py` gains `LocalClient`, implementing the same method
surface as `BackendClient`. Each method delegates to `LocalConnector`,
wraps the returned envelope in `ApiResult`, and translates
`ServiceError` per the §4.2 table. `BackendClient.from_env()` becomes
the single selection point: it returns a `BackendClient` or a
`LocalClient` according to configuration (§4.5), and every caller —
views, toys, tests — is untouched, because both classes honour the same
surface and the same exceptions.

In local mode the frontend process imports the backend package. Two
discovery mechanisms, one per context (open question 1, §9):

- **Shipped standalone:** the backend is installed into the standalone's
  venv as a library (packaging, §6). No path configuration exists.
- **Development:** a `BACKEND_LOCAL_PATH` environment variable names
  the backend checkout; the local client adds it to `sys.path` before
  importing. Unset in local mode → a startup error naming the variable.
  No default path is guessed.

### 4.5 Configuration — the `.env` variables

This is the section that answers "what would I set". Local mode adds
**two** variables to the frontend's `.env`, and reuses the backend's
existing store variables unchanged — in local mode `app/config.py` runs
in the frontend's process, so the store configuration is read from the
same `.env` file the frontend already loads at startup. In the shipped
standalone there is one install root and one `.env` serving both halves.

Frontend `.env` additions:

```ini
# Transport selection: http (default; today's behaviour) or local
# (in-process connector, no backend server). In local mode
# BACKEND_URL is ignored.
BACKEND_TRANSPORT=local

# Development only: path to the schwarzschild-backend checkout.
# Not set in shipped standalone builds (backend installed as a
# library). Required in local mode when developing.
BACKEND_LOCAL_PATH=/path/to/schwarzschild-backend
```

Unchanged, same meanings: `BACKEND_URL` (HTTP mode),
`EXPECTED_API_VERSION`, `API_VERSION_MODE`.

Store variables, read in-process by `app/config.py` in local mode
(identical names and semantics to the backend's `.env` today):

```ini
ROLLUP_SQLITE=            # or ROLLUP_DUCKDB=
PREDICTIVE_SQLITE=        # or PREDICTIVE_DUCKDB=
EVENT_DETAIL_SQLITE=      # slim store; .duckdb suffix also accepted
MIRROR_SQLITE=            # poc_base mirror (event-detail fallback, geometry)
DDA_SQLITE=               # sidecar fallback; slim store preferred when set above
DDA_SETS_JSON=            # CAMEO group definitions for the DDA views
DDA_SIMPLEXES_JSON=       # simplex tokens (Lund compositions; DDA views)
# EVENT_DETAIL_MAX_EVENTS=  # optional cap, as today
```

At startup in local mode the frontend asserts its
`EXPECTED_API_VERSION` against the library's `API_VERSION` constant
(§5) and reports the resolved store paths on the existing
backend-status surface, so a misconfigured standalone fails loudly at
launch rather than per-page.

### 4.6 Operation inventory and phasing

All 25 routes are plain calls over dicts; none needs the transport to
exist. They phase by request-shaping complexity, as scoped on
2026-12-21:

- **Phase 1 — read operations (24):** `/health`, `/dyad-status`,
  `/watchlist`, `/pcs-series`, `/census`, `/census-series`; the `/dev/`
  reads (`dda-daily`, `dda-codes`, `dda-joint`, `country-aggregates`,
  `event-detail`, `event-detail/group`, `health`, `poc-extent`,
  `frame-extent`, `anchors`); the `/lc/` family (`lc-01`, `lc-02`,
  `lc-05`, `lc-06`, `lc-07`, `lc-08`, `lc-09`, `hybrid` — hybrid is a
  GET but compute-heavy; it may move to Phase 2 if its request shaping
  argues for it during the build).
- **Phase 2 — the POST:** `/dev/poc-pipeline` (the one POST; a function
  call over a dict, but the request body carries the pipeline's full
  parameter set, so its service signature is the fiddliest).

## 5. Versioning

Dan's rule, adopted as stated on 2026-12-21:

- The contract version (`API_VERSION`, currently `"1"`) belongs to the
  **service layer**, not to HTTP. It already lives in `app/config.py`;
  only its stated ownership changes.
- An internal analytics change that alters no operation's inputs or
  outputs does not bump the version, and both transports stay in sync
  *by construction* — there is one implementation, so there is nothing
  to apply twice.
- A change to any operation's inputs or outputs is made once, in the
  service layer, bumps the version once, and is inherited by both
  transports simultaneously. "Applied to both simultaneously" is
  therefore a property of the structure, not a discipline.
- Local mode keeps the assertion the hosted mode has: the frontend's
  `EXPECTED_API_VERSION` is checked against the library's constant,
  under the existing `API_VERSION_MODE` semantics (strict fails closed;
  warn surfaces a banner). In the shipped standalone, skew is
  near-impossible — one download, replaced as a unit — but the check is
  nearly free and covers the development setup, where the two repos
  still drift independently (a stale local checkout is a failure mode
  we have actually hit).

## 6. Packaging the standalone

- Add packaging metadata (`pyproject.toml`) to the backend repo so the
  backend package installs with `pip`. **Amendment (2026-12-29, found
  during the build):** the installed package is named
  `schwarzschild_backend`, not `app`. The original reasoning — a
  dedicated venv, so no collision — missed that the *frontend's own
  entry point is a module named `app.py`* which Streamlit places on
  `sys.path` ahead of site-packages: an installed `app` package would
  be shadowed by it, and a speculative `import app` would execute the
  Streamlit script. The source directory keeps the name `app/` (the
  hosted deployment runs `uvicorn app.main:app` from the checkout);
  the pyproject's package-dir mapping installs its contents under
  `schwarzschild_backend`, relative imports are unaffected, and the
  frontend's local client locates candidates with `find_spec`
  (never executing a same-named non-package module): the
  `BACKEND_LOCAL_PATH` checkout's `app` in development, then the
  installed `schwarzschild_backend`.
- Runtime dependencies in local mode are the backend's minus the server:
  the service layer and connector import neither FastAPI, pydantic, nor
  uvicorn, so the standalone need not install them; the frontend gains
  `duckdb` (numpy it already has). Keeping the service layer free of
  web-framework imports is a hard constraint of the §4.1 extraction,
  and it is testable (an import test over `app.service` /
  `app.local_connector` asserting no `fastapi` in `sys.modules`).
- Layout: one install root — frontend, installed backend package, store
  files, one `.env` (§4.5). Launch is `streamlit run app.py` only; no
  second process, no port.
- Data updates are file replacements, as today: the SQLite↔DuckDB
  converter produces the store files, and a standalone can ship
  DuckDB rollup/predictive + SQLite slim to minimise download size.

## 7. Verification

- **Extraction (Phase 0) is behaviour-preserving, proven the usual
  way:** the backend suite passes unchanged, and the existing engine
  A/B payload battery (SQLite vs DuckDB) still passes — it exercises
  the routes, which now sit on the service layer.
- **Transport A/B battery (new):** the pattern the engine battery
  established, applied across transports — every operation is invoked
  through the HTTP route (test client) and through `LocalConnector`
  against the same fixture stores, and the envelopes must be
  identical. No transport-identifying field is introduced into
  provenance; if one is ever proposed, it becomes a documented,
  battery-exempted exception, not a silent difference.
- **Frontend suites in local mode:** the AppTest page suites currently
  assume a live backend (the 8129 rig). Local mode lets them run with
  no server at all; both modes stay in the battery, since hosted HTTP
  remains a supported deployment.

## 8. Sequencing, if commissioned

- **Phase 0 — extraction only.** `app/service.py` + typed errors;
  `main.py` reduced to adapters. No frontend change, no new transport.
  Worth doing even if the standalone never ships: it is the drift-proof
  structure, and it is the prerequisite for everything after.
- **Phase 1 — local transport for the read operations.** Connector,
  `LocalClient`, `BACKEND_TRANSPORT` selection, transport A/B battery,
  AppTest local-mode runs.
- **Phase 2 — `poc-pipeline` + packaging.** The POST operation, the
  backend `pyproject.toml`, a clean-venv standalone smoke build
  (install, one `.env`, launch, page battery against local stores).

## 9. Open questions (Dan's calls)

1. **Development discovery:** `BACKEND_LOCAL_PATH` (this note's
   proposal) vs `pip install -e` of the backend checkout into the
   frontend venv. The variable keeps the two repos' venvs independent;
   the editable install makes imports foolproof but couples the
   environments.
2. **Local mode in the development frontend:** allowed (this note
   assumes yes — it is what makes the no-server AppTest runs and the
   transport battery possible), with the risk that day-to-day
   development stops exercising HTTP. The battery in §7 is the
   mitigation; the alternative is local mode only in the shipped
   standalone, which forfeits the testing win.
3. **The `app` package name:** keep (zero refactor, dedicated venv) or
   rename to something namespaced (a wider, riskier change touching
   every import in the backend repo). This note recommends keep.
   *(Build amendment: the collision is with the frontend's own
   `app.py`, not with anything in the venv — resolved by naming only
   the* installed *package `schwarzschild_backend` via the pyproject
   package-dir mapping; the source tree and every import in it are
   untouched. See §6.)*
4. **Standalone surface scope:** all 25 operations (this note's
   assumption — the connector's cost is per-operation delegation, and
   partial coverage means the standalone silently lacks pages), or
   workflow pages only (v1 + `/lc/`), leaving `/dev/` and R&D
   hosted-only.

## 10. What this design does not do

- **It does not make queries faster.** Every slow thing ever measured
  in this system was query cost, which is identical under either
  transport; localhost HTTP overhead is milliseconds. The case for the
  standalone is deployment shape (one download, one process, no sync),
  not performance.
- **It gives up process isolation in standalone mode.** Streamlit
  reruns execute in the same process that now also holds DuckDB
  connections and query result sets; a heavy query blocks the session
  that issued it, and per-session memory grows. Acceptable for one
  analyst on their own desktop — the stated requirement — and the
  reason HTTP remains the transport for any shared/hosted deployment.
- **It does not retire the API.** The hosted backend, its version gate,
  and the frontend's HTTP client all remain, fully supported; the
  standalone is an additional transport over the same service layer,
  not a replacement.
