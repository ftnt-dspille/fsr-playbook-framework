"""by=raw returns the attributes the caller selected.

The event digest keeps a fixed set of fields, so a query that selected the
process name (to tell two Sysmon process-create events apart) got rows that
looked identical. Selected attributes outside the standard digest now ride
along on each event.
"""
import contextlib

from fsr_playbooks.mcp_server import tools_triage as T


def _drive(monkeypatch, events):
    from fsr_playbooks import execution_api as EA

    def fake_run_op(connector, op, args, confirm=False):
        ep = args.get("endpoint", "")
        if ep.endswith("/eventQuery"):
            return {"ok": True, "data": {"queryId": "q-1"}}
        if ep.endswith("/progress"):
            return {"ok": True, "data": {"progress": 100}}
        if ep.endswith("/results"):
            return {"ok": True, "data": {"events": events}}
        return {"ok": True, "data": {}}

    monkeypatch.setattr(EA, "run_op", fake_run_op, raising=False)
    monkeypatch.setattr(EA, "mute_recording",
                        lambda *a, **k: contextlib.nullcontext(), raising=False)


EVENTS = [
    {"phRecvTime": "2026-12-01T10:00:00Z", "eventType": "Win-Sysmon-1", "hostName": "build-07-NDL-a.example.com",
     "procName": "SharpLdapWhoami.exe", "user": "svc"},
    {"phRecvTime": "2026-12-01T10:01:00Z", "eventType": "Win-Sysmon-1", "hostName": "build-07-NDL-b.example.com",
     "procName": "AdFind.exe", "user": "svc"},
]


def test_selected_attributes_outside_the_digest_are_returned(monkeypatch):
    _drive(monkeypatch, EVENTS)
    out = T.siem_search(by="raw", value='procName CONTAIN "SharpLdap"', select="hostName,procName,user")
    rows = out["events"] if "events" in out else out["results"]
    assert [r["procName"] for r in rows] == ["SharpLdapWhoami.exe", "AdFind.exe"]
    assert rows[0]["src_host"] == "build-07-NDL-a.example.com" and rows[0]["user"] == "svc"


def test_without_select_the_digest_is_unchanged(monkeypatch):
    _drive(monkeypatch, EVENTS)
    out = T.siem_search(by="raw", value='hostName CONTAIN "build-07"')
    rows = out["events"] if "events" in out else out["results"]
    assert all("procName" not in r and "user" not in r for r in rows)


def test_a_model_written_contains_operator_and_raw_message_alias_are_fixed():
    """The agent wrote `rawMessage CONTAINS "x"`; FortiSIEM wants `rawEventMsg CONTAIN`
    and answered a nameless HTTP 400, so the model gave up on the search."""
    clause, renamed = T._canon_attrs('rawMessage CONTAINS "SharpLdapWhoami" AND hostName NOT CONTAINS "x"')
    assert clause == 'rawEventMsg CONTAIN "SharpLdapWhoami" AND hostName NOT CONTAIN "x"'
    assert renamed
    quoted, _ = T._canon_attrs('hostName="a CONTAINS b"')
    assert quoted == 'hostName="a CONTAINS b"'            # values are never rewritten
