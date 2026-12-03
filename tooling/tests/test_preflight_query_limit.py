"""Preflight queries must ask for every row in the URL: the box ignores the body's
``limit`` and pages /api/query results at 30 rows unless ``$limit`` is in the query
string. A collection with more than 30 steps or routes was misread as having fresh
rows, and the push then collided with rows that were live."""
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preflight as pre  # noqa: E402


class _Resp:
    status_code = 200

    def __init__(self, members):
        self._m = members

    def json(self):
        return {"hydra:member": self._m}


class _Session:
    """Behaves like the box: 30 rows per page unless the URL carries $limit."""

    def __init__(self, rows):
        self.rows = rows

    def post(self, url, json=None, **_):
        q = parse_qs(urlparse(url).query)
        cap = int(q["$limit"][0]) if "$limit" in q else 30
        f = json["filters"][0]
        hit = [r for r in self.rows if (r[f["field"]] in f["value"] if f["operator"] == "in" else r[f["field"]] == f["value"])]
        return _Resp(hit[:cap])


class _Client:
    base_url = "https://fortisoar.example.com"
    verify_ssl = False

    def __init__(self, rows):
        self.session = _Session(rows)


def _uuids(n):
    return [f"00000000-0000-0000-0000-{i:012d}" for i in range(n)]


def test_classify_sees_every_live_row_past_thirty():
    uu = _uuids(46)
    client = _Client([{"uuid": u, "deletedAt": None, "name": f"s{i}"} for i, u in enumerate(uu)])
    inv = pre.Inventory(by_entity={"workflow_steps": uu}, names={})
    cls = pre.classify(client, inv)
    assert sorted({r.status for r in cls["workflow_steps"].values()}) == ["live"]


def test_foreign_workflow_check_sees_rows_past_thirty():
    coll = "c0ffee00-0000-0000-0000-000000000000"
    iri = f"/api/3/workflow_collections/{coll}"
    uu = _uuids(40)
    client = _Client([{"uuid": u, "collection": iri, "name": f"w{i}", "deletedAt": None} for i, u in enumerate(uu)])
    foreign = pre.find_foreign_workflows(client, coll, uu[:39])
    assert [f["uuid"] for f in foreign] == [uu[39]]


def test_e2e_cleanup_query_asks_for_its_limit_in_the_url():
    src = (Path(__file__).resolve().parents[1] / "e2e" / "runner.py").read_text()
    assert 'f"/api/query/{module}?$limit=200"' in src
