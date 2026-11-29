"""The configuration listing is paginated and ignores limit: every page must
be read, or configs past page 1 are hidden from a caller-bound session."""
from types import SimpleNamespace

import pytest

from fsr_playbooks.mcp_server import caller_scope as cs

TEAM = "11111111-1111-1111-1111-111111111111"


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status_code = body, status

    def json(self):
        return self._b


def _page(rows, nxt):
    return {"status": "ok", "totalItems": 5, "itemsPerPage": 2,
            "nextPage": nxt, "previousPage": None, "data": rows}


PAGES = {
    1: _page([{"config_id": "c1", "teams": []},
              {"config_id": "c2", "teams": []}], 2),
    2: _page([{"config_id": "c3", "teams": []},
              {"config_id": "c4", "teams": []}], 3),
    3: _page([{"config_id": "snow", "teams": []}], None),
}


class _Session:
    def get(self, url, verify=None):
        if "/api/3/people/" in url:
            return _Resp({"teams": [f"/api/3/teams/{TEAM}"]})
        page = int(url.split("page=")[1].split("&")[0]) if "page=" in url else 1
        return _Resp(PAGES[page])


@pytest.fixture
def client():
    cs._CONFIG_TEAMS.update(ts=0.0, by_id=None)
    cs._TEAMS_CACHE.clear()
    tok = cs.set_caller("22222222-2222-2222-2222-222222222222")
    yield SimpleNamespace(session=_Session(), base_url="https://x", verify_ssl=False)
    cs.reset_caller(tok)
    cs._CONFIG_TEAMS.update(ts=0.0, by_id=None)
    cs._TEAMS_CACHE.clear()


def test_config_teams_reads_every_page(client):
    by_id = cs._config_teams(client)
    assert set(by_id) == {"c1", "c2", "c3", "c4", "snow"}
    assert by_id["snow"] == frozenset()


def test_filter_rows_keeps_public_config_on_last_page(client):
    rows = [{"name": "servicenow", "configuration": [{"config_id": "snow"}]}]
    out = cs.filter_rows(client, rows)
    assert len(out) == 1 and out[0]["configuration"] == [{"config_id": "snow"}]
