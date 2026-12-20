"""The API endpoint probe keeps the endpoint rows and no unread payloads.

`api_endpoint_examples` (raw Hydra root payloads) and `api_endpoint_params` had
no reader and, for params, no writer. The probe no longer stores the payload, and
fresh catalogs no longer create either table. Catalogs built earlier keep them.
"""
from __future__ import annotations

import sqlite3

import pytest
from probes import _env, probe_api_endpoints
from probes import common as probes_common

SCHEMA_PATH = probes_common.SCHEMA_PATH


class _RootClient:
    """Answers the one request the root probe makes: GET /api/3/."""

    base_url = "https://soar.example"

    def __init__(self, root):
        self._root = root
        self.paths: list[str] = []

    def get(self, path, **_):
        self.paths.append(path)
        return self._root


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA_PATH.read_text())
    c.commit()
    yield c
    c.close()


@pytest.fixture
def root_client(monkeypatch):
    root = {
        "@context": "/api/3/contexts/Entrypoint",
        "connectors": "/api/3/connectors",
        "teams": "/api/3/teams",
    }
    client = _RootClient(root)
    monkeypatch.setattr(_env, "is_conditional_enabled", lambda: False)
    monkeypatch.setattr(_env, "get_client", lambda: client)
    return client


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_root_probe_stores_endpoints_but_no_example_payload(conn, root_client):
    count, errors = probe_api_endpoints._live_hydra(conn)

    assert errors == []
    assert count > 0
    assert root_client.paths == ["/api/3/"]
    paths = {r[0] for r in conn.execute("SELECT path_pattern FROM api_endpoints")}
    assert {"/api/3/connectors", "/api/3/teams", "/api/3/"} <= paths
    # The tested_pass verification for the root still lands.
    v = conn.execute(
        "SELECT status FROM verifications WHERE kind='api_endpoint' AND key='GET /api/3/'"
    ).fetchone()
    assert v is not None and v[0] == "tested_pass"


def test_fresh_schema_creates_no_unread_tables():
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA_PATH.read_text())
    tables = _tables(c)
    c.close()
    assert "api_endpoints" in tables
    assert "api_endpoint_params" not in tables
    assert "api_endpoint_examples" not in tables


def test_probe_owns_only_api_endpoints():
    assert probes_common.PROBE_TABLES["probe_api_endpoints"] == ("api_endpoints",)


def test_wipe_runs_on_a_fresh_schema(conn):
    conn.execute("INSERT INTO api_endpoints (path_pattern, http_method, service, source) "
                 "VALUES ('/api/3/x', 'GET', 'php', 'hydra_root')")
    probes_common.wipe_probe_tables(conn, "probe_api_endpoints")
    assert conn.execute("SELECT COUNT(*) FROM api_endpoints").fetchone()[0] == 0
