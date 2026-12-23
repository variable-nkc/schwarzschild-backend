"""Mirror-shape guard (Dan, 2026-12-23): MIRROR_SQLITE names the
mirror only. A slim event store configured there is a
misconfiguration and must fail loudly (503 naming the fix),
never serve as a "mirror". The slim store belongs in
EVENT_DETAIL_SQLITE, which the resolvers prefer when set and
the file exists.
"""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import create_app


def _mk(path, tables):
    con = sqlite3.connect(path)
    for t in tables:
        con.execute(f"CREATE TABLE {t} (x INTEGER)")
    con.commit()
    con.close()
    return path


@pytest.fixture()
def slim_file(tmp_path):
    return _mk(tmp_path / "slim.sqlite",
               ["_ed_meta", "ed_events", "dda", "gdelt_codes_country"])


@pytest.fixture()
def mirror_file(tmp_path):
    return _mk(tmp_path / "mirror.sqlite",
               ["gdelt_events_core", "gdelt_codes_country",
                "analytics_dyad_date_actions"])


def test_is_slim_store(slim_file, mirror_file):
    assert config.is_slim_store(slim_file) is True
    assert config.is_slim_store(mirror_file) is False


def test_geometry_db_rejects_slim_at_mirror(monkeypatch, slim_file):
    monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    monkeypatch.setenv("MIRROR_SQLITE", str(slim_file))
    with pytest.raises(config.MirrorShapeError):
        config.geometry_db()


def test_geometry_db_falls_back_to_real_mirror(monkeypatch, mirror_file):
    monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    monkeypatch.setenv("MIRROR_SQLITE", str(mirror_file))
    path, source, fell_back = config.geometry_db()
    assert (path, source, fell_back) == (mirror_file, "mirror", False)


def test_event_detail_endpoint_503s_on_slim_at_mirror(
        monkeypatch, slim_file):
    monkeypatch.delenv("EVENT_DETAIL_SQLITE", raising=False)
    monkeypatch.setenv("MIRROR_SQLITE", str(slim_file))
    client = TestClient(create_app(), raise_server_exceptions=False)
    r = client.get("/dev/event-detail",
                   params={"iso1": "AAA", "iso2": "BBB"})
    assert r.status_code == 503
    assert "slim" in r.json()["detail"]
    assert "EVENT_DETAIL_SQLITE" in r.json()["detail"]
