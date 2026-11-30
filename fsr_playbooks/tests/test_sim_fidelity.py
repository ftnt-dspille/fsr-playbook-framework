"""The offline sim reproduces two appliance behaviours that used to show up
only on a live box: the paginated configuration listing and FortiEDR's
console-local times."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from fsr_playbooks.mcp_server import _sim_client as sc
from fsr_playbooks.mcp_server import caller_scope as cs
from fsr_playbooks.mcp_server import tools_edr as E

CALLER = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def caller():
    cs._CONFIG_TEAMS.update(ts=0.0, by_id=None)
    cs._TEAMS_CACHE.clear()
    tok = cs.set_caller(CALLER)
    yield sc.SimulatedFSRClient()
    cs.reset_caller(tok)
    cs._CONFIG_TEAMS.update(ts=0.0, by_id=None)
    cs._TEAMS_CACHE.clear()


def test_listing_is_a_real_paginated_envelope():
    url = "/api/integration/configuration/?format=json&page="
    p1 = sc._route_status("GET", url + "1", None)[1]
    p2 = sc._route_status("GET", url + "2", None)[1]
    assert p1["itemsPerPage"] == 30 and len(p1["data"]) == 30
    assert p1["totalItems"] > 30 and p1["nextPage"] == 2 and p1["previousPage"] is None
    assert p2["previousPage"] == 1 and p2["nextPage"] is None
    assert "sim-servicenow-mock" not in {r["config_id"] for r in p1["data"]}
    assert "sim-servicenow-mock" in {r["config_id"] for r in p2["data"]}


def test_public_config_on_page_two_is_visible_to_a_bound_caller(caller):
    rows = [{"name": "servicenow", "configuration": [
        {"config_id": "sim-servicenow-mock"},
        {"config_id": "sim-servicenow-private"}]},
        {"name": "virustotal", "configuration": [{"config_id": "sim-virustotal"}]}]
    out = {r["name"]: r for r in cs.filter_rows(caller, rows)}
    assert [c["config_id"] for c in out["servicenow"]["configuration"]] == [
        "sim-servicenow-mock"]
    assert "virustotal" in out


def _sim_run(op, params):
    """run_op's seam, answered by the sim's execute route (the reference DB in
    a clean checkout does not carry FortiEDR, so run_op's store gate would
    refuse before reaching the fixture)."""
    status, body = sc._route_status("POST", "/api/integration/execute/", {
        "connector": "fortinet-fortiedr", "operation": op, "params": params})
    assert status == 200
    return {"ok": True, "data": body["data"]}


def test_edr_host_converts_console_local_times_to_utc(monkeypatch):
    monkeypatch.setattr(E, "_run", _sim_run)
    monkeypatch.setattr(E, "_covering_days", lambda w: (1, None))
    monkeypatch.setattr(E, "_record_hunt_step", lambda *a, **k: None)
    out = E.edr_host(host="ubuntu")
    assert out["ok"], out
    # The fixture must stay off UTC, or the conversion below is a no-op.
    assert out["times"] == {"zone": "UTC", "console_utc_offset_minutes": -360}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    seen = datetime.strptime(out["collectors"][0]["lastSeenTime"],
                             "%Y-%m-%dT%H:%M:%SZ")
    assert abs(now - seen) < timedelta(minutes=10)
    for ev in out["events"]["samples"]:
        assert ev["firstSeen"].endswith("Z") and ev["lastSeen"].endswith("Z")
        assert now - datetime.strptime(
            ev["lastSeen"], "%Y-%m-%dT%H:%M:%SZ") < timedelta(hours=2)
