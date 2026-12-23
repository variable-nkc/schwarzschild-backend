"""Format-v2 store decoding (rollup + predictive).

The producers (seqbayes.storefmt, format v2, 2026-12-22) store
small integer ids instead of repeated text labels, Julian-day
integers instead of ISO date strings, and per-build constants in
reference tables inside the same file:

  rollup:      ref_set, ref_direction, ref_label,
               ref_insufficient_sets, ref_build_stamp, store_meta
  predictive:  ref_set (carries the build's per-set k/bar),
               ref_grade, store_meta

This module is the backend's read boundary for that format. It
loads a file's dictionaries once (cached per path + file stamp),
verifies store_meta's format_version, and decodes rows back to
the v1 payload shape, so every endpoint payload is unchanged.
A file that is not format v2 raises StoreFormatError — loud
refusal, never a silent misread of ids as labels (main.py maps
it to a 503 naming the rebuild).

The id assignments are the producers' canonical ones; the maps
here are read from each file's own reference tables, so a file
always describes itself.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3
from pathlib import Path

FORMAT_VERSION = 2
_JD_OFFSET = 1721424  # jd = date.toordinal() + this (slim-store codec)


class StoreFormatError(Exception):
    """A rollup/predictive file is not in the format this
    backend serves (v2). Raised at the read boundary; main.py
    turns it into a 503."""


def iso_to_jd(iso: str) -> int:
    return _dt.date.fromisoformat(iso).toordinal() + _JD_OFFSET


def jd_to_iso(jd: int) -> str:
    return _dt.date.fromordinal(int(jd) - _JD_OFFSET).isoformat()


def _check_format(conn, path: Path, what: str) -> None:
    try:
        row = conn.execute(
            "SELECT value FROM store_meta "
            "WHERE key = 'format_version'").fetchone()
    except sqlite3.Error:
        row = None
    if row is None or int(row[0]) != FORMAT_VERSION:
        raise StoreFormatError(
            f"{what} at {path} is not a format-v{FORMAT_VERSION} "
            f"store (store_meta format_version missing or "
            f"different); rebuild it with the current build "
            f"before serving")


class RollupFormat:
    """A rollup file's dictionaries + row decoding."""

    def __init__(self, conn, path: Path):
        _check_format(conn, path, "rollup store")
        self.labels = {r[0]: r[1] for r in conn.execute(
            "SELECT id, label FROM ref_label")}
        self.label_ids = {v: k for k, v in self.labels.items()}
        self.directions = {r[0]: r[1] for r in conn.execute(
            "SELECT id, label FROM ref_direction")}
        self.sets = {r[0]: r[1] for r in conn.execute(
            "SELECT id, name FROM ref_set")}
        self.insufficient = {r[0]: r[1] for r in conn.execute(
            "SELECT id, sets_csv FROM ref_insufficient_sets")}
        self.stamps = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
            "SELECT id, computed_at, config_profile, build_id "
            "FROM ref_build_stamp")}

    def decode_row(self, row) -> dict:
        """A SELECT * rollup row (dict-like) -> the v1 payload
        dict: ids resolved to text, as_of back to an ISO string,
        the build stamp's columns restored, *_id keys dropped."""
        out = {}
        stamp = None
        for key, val in dict(row).items():
            if key == "as_of":
                out["as_of"] = jd_to_iso(val) if val is not None \
                    else None
            elif key == "label_id":
                out["label"] = self.labels.get(val) \
                    if val is not None else None
            elif key == "dir_summary_set_id":
                out["dir_summary_set"] = self.sets.get(val) \
                    if val is not None else None
            elif key == "dir_summary_direction_id":
                out["dir_summary_direction"] = \
                    self.directions.get(val) if val is not None \
                    else None
            elif key == "max_exc45_set_id":
                out["max_exc45_set"] = self.sets.get(val) \
                    if val is not None else None
            elif key == "insufficient_sets_id":
                out["insufficient_sets"] = \
                    self.insufficient.get(val) if val is not None \
                    else None
            elif key.startswith("dir_r") and key.endswith("_id"):
                out[key[:-3]] = self.directions.get(val) \
                    if val is not None else None
            elif key == "build_stamp_id":
                stamp = self.stamps.get(val)
            else:
                out[key] = val
        if stamp is not None:
            (out["computed_at"], out["config_profile"],
             out["build_id"]) = stamp
        return out


class PredictiveFormat:
    """A predictive file's dictionaries."""

    def __init__(self, conn, path: Path):
        _check_format(conn, path, "predictive store")
        # id -> (name, k, bar)
        self.sets = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
            "SELECT id, name, k, bar FROM ref_set")}
        self.set_names = {i: v[0] for i, v in self.sets.items()}
        self.grades = {r[0]: r[1] for r in conn.execute(
            "SELECT id, label FROM ref_grade")}


_CACHE: dict[tuple, object] = {}


def _cached(path: Path, kind: str, cls):
    from . import db
    st = path.stat()
    key = (kind, str(path), st.st_mtime_ns, st.st_size)
    fmt = _CACHE.get(key)
    if fmt is None:
        with db.connect(path) as conn:
            fmt = cls(conn, path)
        _CACHE[key] = fmt
    return fmt


def rollup_format(path: Path) -> RollupFormat:
    return _cached(path, "rollup", RollupFormat)


def predictive_format(path: Path) -> PredictiveFormat:
    return _cached(path, "predictive", PredictiveFormat)
