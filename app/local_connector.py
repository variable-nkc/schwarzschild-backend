"""The nonhosted connector: the in-process transport's backend half.

A ``LocalConnector`` exposes every backend operation as a plain
method call for a frontend running in the same process (the
standalone deployment — see
``docs/STANDALONE_TRANSPORT_DESIGN.md``). Each method delegates
to the transport-neutral service layer (``app/service.py``) and
returns the full response envelope dict — the same dict the HTTP
route serialises as its response body — or raises
``service.ServiceError``, whose ``status``/``code``/``message``
are exactly what the HTTP transport would have answered with.

The connector holds no logic of its own: no queries, no envelope
assembly, no error policy. Configuration is the backend's own
(``app/config.py`` reads the store paths from the environment),
so a standalone's single ``.env`` serves both halves.

Method signatures mirror the service functions (already-parsed
values, ``expected_version`` last); shaping client-shaped inputs
(joined dyad lists, split codes) into these calls is the
frontend local client's job, exactly as it shapes HTTP query
parameters today.
"""

from __future__ import annotations

from . import service


class LocalConnector:
    """One method per backend operation, delegating to the
    service layer. Stateless: configuration is read from the
    environment at call time, as the HTTP app reads it."""

    # --- v1 operations -------------------------------------------------

    def health(self) -> dict:
        return service.health()

    def dyad_status(
        self,
        iso1: str | None = None,
        iso2: str | None = None,
        dyads: str | None = None,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.dyad_status(
            iso1, iso2, dyads, as_of, expected_version)

    def watchlist(
        self,
        as_of: str | None = None,
        limit: int = 100,
        labels: list[str] | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.watchlist(
            as_of, limit, labels, expected_version)

    def pcs_series(
        self,
        iso1: str | None = None,
        iso2: str | None = None,
        dyads: str | None = None,
        basic: bool = False,
        expected_version: str | None = None,
    ) -> dict:
        return service.pcs_series(
            iso1, iso2, dyads, basic, expected_version)

    def census(
        self,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.census(as_of, expected_version)

    def census_series(
        self,
        expected_version: str | None = None,
    ) -> dict:
        return service.census_series(expected_version)

    # --- DEV ONLY operations (/dev/) -----------------------------------

    def dda_daily(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        window: int = 60,
        expected_version: str | None = None,
    ) -> dict:
        return service.dda_daily(
            iso1, iso2, as_of, window, expected_version)

    def dda_codes(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        window: int = 60,
        expected_version: str | None = None,
    ) -> dict:
        return service.dda_codes(
            iso1, iso2, as_of, window, expected_version)

    def dda_joint(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        window: int = 60,
        expected_version: str | None = None,
    ) -> dict:
        return service.dda_joint(
            iso1, iso2, as_of, window, expected_version)

    def country_aggregates(
        self,
        as_of: str | None = None,
        dyads: str | None = None,
        view: str = "involvement",
        expected_version: str | None = None,
    ) -> dict:
        return service.country_aggregates(
            as_of, dyads, view, expected_version)

    def event_detail(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.event_detail(
            iso1, iso2, as_of, expected_version)

    def event_detail_group(
        self,
        iso1: str,
        iso2: str,
        window: str,
        kind: str,
        key: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.event_detail_group(
            iso1, iso2, window, kind, key, as_of,
            expected_version)

    def dev_health(
        self,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.dev_health(as_of, expected_version)

    # --- DEV ONLY Look-Closer operations (/lc/) -------------------------

    def lc_01(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_01(iso1, iso2, as_of, expected_version)

    def lc_02(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_02(iso1, iso2, as_of, expected_version)

    def lc_05(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_05(iso1, iso2, as_of, expected_version)

    def lc_06(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_06(iso1, iso2, as_of, expected_version)

    def lc_07(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_07(iso1, iso2, as_of, expected_version)

    def lc_08(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_08(iso1, iso2, as_of, expected_version)

    def lc_09(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_09(iso1, iso2, as_of, expected_version)

    def lc_hybrid(
        self,
        iso1: str,
        iso2: str,
        as_of: str | None = None,
        model: str = "F2",
        half_life: float = 7.0,
        w_cap: float = 0.0,
        w_alpha: float = 1.0,
        expected_version: str | None = None,
    ) -> dict:
        return service.lc_hybrid(
            iso1, iso2, as_of, model, half_life, w_cap, w_alpha,
            expected_version)

    # --- DEV ONLY PoC / extent / anchors operations (/dev/) ------------

    def poc_pipeline(
        self,
        body: object,
        expected_version: str | None = None,
    ) -> dict:
        return service.poc_pipeline(body, expected_version)

    def poc_extent(
        self,
        iso1: str,
        iso2: str,
        expected_version: str | None = None,
    ) -> dict:
        return service.poc_extent(iso1, iso2, expected_version)

    def frame_extent(
        self,
        expected_version: str | None = None,
    ) -> dict:
        return service.frame_extent(expected_version)

    def anchors(
        self,
        iso1: str,
        iso2: str,
        start: str | None = None,
        as_of: str | None = None,
        expected_version: str | None = None,
    ) -> dict:
        return service.anchors(
            iso1, iso2, start, as_of, expected_version)
