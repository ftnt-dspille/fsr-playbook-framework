"""FortiEDR times are console-local with no offset; edr_host reports UTC.

The offset is read off a Running collector's last heartbeat, so a console six
hours behind UTC no longer makes an in-window detection look out of window.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fsr_playbooks.mcp_server import tools_edr as E


def _local(off_h, minutes_ago=0):
    t = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=off_h)
    return (t - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _fake(monkeypatch, state, off_h=-6):
    calls = {}

    def run(op, params):
        if op == "get_collector_list":
            return {"ok": True, "data": [{"name": "h1", "state": state,
                                          "lastSeenTime": _local(off_h, 3)}]}
        calls["params"] = params
        return {"ok": True, "data": [{"firstSeen": _local(off_h, 60),
                                      "lastSeen": "2030-01-02 03:04"}]}

    monkeypatch.setattr(E, "_run", run)
    monkeypatch.setattr(E, "_covering_days", lambda w: (1, None))
    monkeypatch.setattr(E, "_record_hunt_step", lambda *a, **k: None)
    return calls


def test_running_collector_gives_utc_times_and_local_bounds(monkeypatch):
    calls = _fake(monkeypatch, "Running")
    out = E.edr_host(host="h1")
    assert out["times"] == {"zone": "UTC", "console_utc_offset_minutes": -360}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    seen = datetime.strptime(out["collectors"][0]["lastSeenTime"], "%Y-%m-%dT%H:%M:%SZ")
    assert abs(now - seen) < timedelta(minutes=10)
    sample = out["events"]["samples"][0]
    assert sample["lastSeen"] == "2030-01-02T09:04:00Z"
    frm = datetime.strptime(calls["params"]["lastSeenTo"], "%Y-%m-%dT%H:%M:%S.000Z")
    assert abs((now - timedelta(hours=6)) - frm) < timedelta(minutes=2)


def test_no_running_collector_leaves_times_marked_unknown(monkeypatch):
    _fake(monkeypatch, "Disconnected")
    out = E.edr_host(host="h1")
    assert out["times"] == {"zone": "console_local_unknown_offset"}
    assert out["events"]["samples"][0]["lastSeen"] == "2030-01-02 03:04"
