"""`fgt_state`: the live state of a FortiGate's VPN tunnels and interfaces.

Offline: the firewall's REST answers are canned dicts returned by a fake
`run_op` (the fortigatev2 connector operation) and the configuration list is
faked, so these pin the
tool's contract -- read-only paths, the typed digest a verdict cites, the gap
results when the firewall or its configuration is unusable, and that neither the
API token nor the address ever reaches the result.
"""
from __future__ import annotations

import json

import pytest

import fsr_playbooks.mcp_server.tools_execution as texec
from fsr_playbooks.llm.tools import SAFE_TOOLS, TOOL_TIERS
from fsr_playbooks.mcp_server import _shared
from fsr_playbooks.mcp_server import tools_fgt as tf

TOKEN = "tok-SECRET-123"
CID = "cfg-1"

STATUS = {"version": "v7.4.3", "serial": "FGVM0000000001",
          "results": {"hostname": "FGT-HQ"}}
IPSEC = {"results": [
    {"name": "to-branch", "type": "automatic", "rgwy": "198.51.100.7",
     "creation_time": 1700000000, "incoming_bytes": 10, "outgoing_bytes": 20,
     "proxyid": [
         {"p2name": "p2a", "status": "up", "expire": 900,
          "proxy_src": [{"subnet": "198.51.100.0/24"}],
          "proxy_dst": [{"subnet": "203.0.113.0/24"}],
          "incoming_bytes": 5, "outgoing_bytes": 6},
         {"p2name": "p2b", "status": "down", "proxy_src": [], "proxy_dst": []}]},
    {"name": "to-dc", "rgwy": "198.51.100.9", "proxyid": [
        {"p2name": "p2", "status": "up"}]},
]}
DEFINED = {"results": [{"name": "to-branch", "remote-gw": "198.51.100.7"},
                       {"name": "to-dc", "remote-gw": "198.51.100.9"},
                       {"name": "to-lab", "remote-gw": "203.0.113.5"}]}
IFACES = {"results": {
    "port1": {"name": "port1", "link": True, "ip": "198.51.100.1", "speed": 1000,
              "rx_errors": 0, "tx_errors": 0},
    "wan2": {"name": "wan2", "link": False, "ip": "0.0.0.0", "speed": 0,
             "rx_errors": 3}}}


class _Client:
    """The platform client; the tool reads configuration NAMES only."""
    base_url, verify_ssl = "", False


class _Boom(Exception):
    pass


def _rows(connector="fortigatev2"):
    return [{"name": connector,
             "configuration": [{"config_id": CID, "name": "fortigate-lab",
                                "default": True}]}]


@pytest.fixture
def box(monkeypatch):
    """A box with one fortigatev2 configuration; captures every connector call
    the tool makes (it must reach the firewall only through `run_op`)."""
    import fsr_playbooks.execution_api as xapi
    calls: list[dict] = []
    monkeypatch.setattr(_shared, "_live_client", lambda: _Client())
    monkeypatch.setattr(texec, "_configured_rows", lambda c: _rows())
    answers = {tf._PATHS["status"]: STATUS, tf._PATHS["tunnels"]: IPSEC,
               tf._PATHS["defined_tunnels"]: DEFINED, tf._PATHS["interfaces"]: IFACES}

    def fake_run_op(connector, op, params=None, config="", confirm=False,
                    step_name="", summarize=True):
        calls.append({"connector": connector, "op": op, "params": params,
                      "config": config, "confirm": confirm,
                      "summarize": summarize})
        ans = answers[params["endpoint"]]
        if isinstance(ans, Exception):
            raise ans
        if isinstance(ans, dict) and ans.get("ok") is False:
            return ans
        return {"ok": True, "data": ans}

    monkeypatch.setattr(xapi, "run_op", fake_run_op)
    return calls, answers


def test_tunnels_digest_is_typed_and_cites_the_gate(box):
    calls, _ = box
    out = tf.fgt_state()
    assert out["ok"] and out["op"] == "fgt_state"
    assert out["gate"] == {"config": "fortigate-lab", "hostname": "FGT-HQ",
                           "version": "v7.4.3", "serial": "FGVM0000000001"}
    by = {t["name"]: t for t in out["tunnels"]}
    assert by["to-branch"]["state"] == "partial"
    assert by["to-branch"]["remote_gateway"] == "198.51.100.7"
    assert by["to-branch"]["established"] == "2023-11-14T22:13:20Z"
    sel = {s["name"]: s for s in by["to-branch"]["selectors"]}
    assert sel["p2a"]["state"] == "up" and sel["p2a"]["remote"] == ["203.0.113.0/24"]
    assert sel["p2b"]["state"] == "down"
    assert by["to-dc"]["state"] == "up"
    assert out["read_at"].endswith("Z")


def test_a_configured_tunnel_with_no_sa_is_listed_down(box):
    out = tf.fgt_state()
    lab = next(t for t in out["tunnels"] if t["name"] == "to-lab")
    assert lab["state"] == "down" and lab["configured_only"] is True
    assert lab["remote_gateway"] == "203.0.113.5"
    assert out["summary"] == {"total": 3, "partial": 1, "up": 1, "down": 1}
    # worst first, so a truncated list never hides the down tunnel
    assert out["tunnels"][0]["state"] == "down"


def test_unreadable_config_says_so_instead_of_hiding_a_down_tunnel(box):
    _, answers = box
    answers[tf._PATHS["defined_tunnels"]] = {
        "ok": False, "code": "execution_failed", "message": "Unauthorized: Wrong API key"}
    out = tf.fgt_state()
    assert out["ok"] and {t["name"] for t in out["tunnels"]} == {"to-branch", "to-dc"}
    assert "could not be read" in out["note"]


def test_name_filter_and_miss(box):
    out = tf.fgt_state(name="to-dc")
    assert [t["name"] for t in out["tunnels"]] == ["to-dc"]
    miss = tf.fgt_state(name="nope")
    assert miss["ok"] and miss["tunnels"] == [] and "nope" in miss["note"]


def test_interfaces_link_state_down_first(box):
    out = tf.fgt_state(by="interfaces")
    assert [i["name"] for i in out["interfaces"]] == ["wan2", "port1"]
    assert out["interfaces"][0]["link"] == "down"
    assert out["interfaces"][0]["rx_errors"] == 3
    assert out["summary"] == {"total": 2, "down": 1, "up": 1}


def test_reads_go_through_the_fortigatev2_connector_op(box):
    calls, _ = box
    out = tf.fgt_state()
    tf.fgt_state(by="interfaces")
    assert calls and all(c["connector"] == "fortigatev2"
                         and c["op"] == "execute_api_request"
                         and c["params"]["method"] == "GET"
                         and c["config"] == "fortigate-lab"
                         and c["confirm"] is False and c["summarize"] is False
                         for c in calls)
    assert {c["params"]["endpoint"] for c in calls} <= set(tf._PATHS.values())
    # the connector adds the configuration's vdom; the tool sends none
    assert all("vdom" not in (c["params"].get("query_params") or {}) for c in calls)
    blob = json.dumps(out)
    assert TOKEN not in blob and "fw.example.com" not in blob


def test_the_configuration_secrets_are_never_read(box, monkeypatch):
    """Nothing in the tool touches the configuration API (it returns the api_key
    encrypted, which is the 401 this routing replaces)."""
    class Trap(_Client):
        class session:  # noqa: N801
            @staticmethod
            def get(*a, **k):
                raise AssertionError("the configuration endpoint was read")
    monkeypatch.setattr(_shared, "_live_client", lambda: Trap())
    assert tf.fgt_state()["ok"] is True


def test_path_outside_the_allowlist_is_refused():
    with pytest.raises(tf._GateError) as e:
        tf._get({"name": "fortigate-lab"},
                "/api/v2/monitor/system/config/restore")
    assert e.value.code == "op_request_rejected"


def test_unreachable_firewall_is_a_gap_not_an_invented_state(box):
    _, answers = box
    answers[tf._PATHS["tunnels"]] = {
        "ok": False, "code": "transport_failed",
        "message": "request to https://fw.example.com:8443 timed out"}
    out = tf.fgt_state()
    assert out["ok"] is False and out["partial"] is True
    assert out["code"] == "transport_failed"
    assert "tunnels" not in out and "could not be reached" in " ".join(out["unknowns"])
    assert TOKEN not in json.dumps(out) and "fw.example.com" not in json.dumps(out)


def test_rejected_token_names_the_cause_without_the_connectors_text(box):
    _, answers = box
    answers[tf._PATHS["tunnels"]] = {
        "ok": False, "code": "execution_failed",
        "message": "Unauthorized: Wrong API key provided (https://fw.example.com)"}
    out = tf.fgt_state()
    assert out["ok"] is False and out["code"] == "op_request_rejected"
    assert "token" in out["message"]
    assert "fw.example.com" not in json.dumps(out)


def test_a_platform_exception_is_a_gap_and_leaks_nothing(box, monkeypatch):
    import fsr_playbooks.execution_api as xapi

    def boom(*a, **k):
        raise _Boom(f"https://fw.example.com {TOKEN}")
    monkeypatch.setattr(xapi, "run_op", boom)
    out = tf.fgt_state()
    assert out["ok"] is False and out["code"] == "transport_failed"
    assert TOKEN not in json.dumps(out) and "fw.example.com" not in json.dumps(out)


def test_connector_not_installed_is_a_clean_gap(box, monkeypatch):
    """No fortigatev2 on the box (a fortigate-firewall one does not count): a gap
    result naming the connector, and no op call at all."""
    calls, _ = box
    monkeypatch.setattr(texec, "_configured_rows",
                        lambda c: _rows("fortigate-firewall"))
    out = tf.fgt_state()
    assert out["ok"] is False and out["partial"] is True
    assert out["code"] == "connector_not_configured"
    assert "fortigatev2" in out["message"] and calls == []


def test_a_stale_catalog_is_retried_once_not_called_not_installed(box, monkeypatch):
    """A connector installed after the catalog was warmed answers `stale_catalog`
    on the first call (and triggers the re-warm); the tool asks again once."""
    import fsr_playbooks.execution_api as xapi
    monkeypatch.setattr(tf, "_STALE_RETRY_S", 0)
    calls, answers = box
    real = xapi.run_op
    seen = {"n": 0}

    def flaky(*a, **k):
        seen["n"] += 1
        if seen["n"] == 1:
            return {"ok": False, "code": "stale_catalog", "message": "x"}
        return real(*a, **k)
    monkeypatch.setattr(xapi, "run_op", flaky)
    out = tf.fgt_state()
    assert out["ok"] is True and out["summary"]["total"] == 3
    assert out["gate"]["hostname"] == "FGT-HQ"  # the retried first call


def test_a_catalog_that_stays_stale_says_refreshing(box, monkeypatch):
    monkeypatch.setattr(tf, "_STALE_RETRY_S", 0)
    _, answers = box
    answers[tf._PATHS["tunnels"]] = {"ok": False, "code": "stale_catalog", "message": "x"}
    out = tf.fgt_state()
    assert out["ok"] is False and "refreshing" in out["message"]


def test_catalog_says_unknown_connector_is_the_same_gap(box):
    _, answers = box
    answers[tf._PATHS["tunnels"]] = {"ok": False, "code": "unknown_connector",
                                     "message": "connector not found in store"}
    out = tf.fgt_state()
    assert out["ok"] is False and out["code"] == "connector_not_configured"
    assert "fortigatev2" in out["message"]


def test_no_fortigate_configuration_is_a_clean_error(monkeypatch):
    monkeypatch.setattr(_shared, "_live_client", lambda: _Client())
    monkeypatch.setattr(texec, "_configured_rows", lambda c: [])
    out = tf.fgt_state()
    assert out["ok"] is False and out["code"] == "connector_not_configured"


def test_unknown_config_name_lists_the_real_ones(box):
    out = tf.fgt_state(config="branch-fw")
    assert out["ok"] is False and "fortigate-lab" in out["message"]


def test_no_live_client_is_a_gap(monkeypatch):
    monkeypatch.setattr(_shared, "_live_client", lambda: None)
    assert tf.fgt_state()["ok"] is False


def test_bad_by_and_limit(box):
    assert tf.fgt_state(by="routes")["code"] == "bad_argument"
    out = tf.fgt_state(limit=1)
    assert len(out["tunnels"]) == 1 and out["truncated"] is True
    assert out["summary"]["total"] == 3


def test_registered_as_a_tier1_triage_read():
    from fsr_playbooks.llm.intents import TRIAGE_ONLY_TOOLS
    from fsr_playbooks.llm.tools import REGISTRY
    assert "fgt_state" in SAFE_TOOLS and TOOL_TIERS["fgt_state"] == 1
    assert "fgt_state" in TRIAGE_ONLY_TOOLS and "fgt_state" in REGISTRY
