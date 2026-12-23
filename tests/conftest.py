"""Make the repo root importable so `import app` works from any cwd."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def _no_predictive_leak(monkeypatch: pytest.MonkeyPatch):
    """Keep the developer .env's PREDICTIVE_SQLITE out of tests.

    The repo .env (loaded by app.config) points PREDICTIVE_SQLITE
    at a real predictive store on the dev machine. Tests that do
    not configure a predictive of their own must see "unserved",
    not whatever that file happens to be — since format v2 the
    attach path refuses a non-v2 file loudly, which turned the
    leak into 503s. Tests that serve a predictive set the var
    themselves after this fixture runs.
    """
    monkeypatch.delenv("PREDICTIVE_SQLITE", raising=False)
    monkeypatch.delenv("PREDICTIVE_DUCKDB", raising=False)
