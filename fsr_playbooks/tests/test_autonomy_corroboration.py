"""The evidence floor: a rule can demand that more than one intel source back
the rating before it acts on its own."""
from __future__ import annotations

import pytest

from fsr_playbooks.llm.autonomy import evaluate, parse_policy

EXT = "203.0.113.9"
FLOOR = {"sufficient_alone": ["FortiGuard"], "min_sources": 2,
         "agree_rated": "suspicious", "min_hits": {"VirusTotal": 5}}


def _vt(mal, total=92):
    return {"source": "VirusTotal", "verdict": "malicious" if mal else "clean",
            "severity": "error" if mal >= 3 else "warning" if mal else "ok",
            "score_str": f"{mal}/{total}"}


FG_MAL = {"source": "FortiGuard", "verdict": "malicious", "severity": "error", "score_str": "81/100"}
FG_CAT = {"source": "FortiGuard", "verdict": "malicious", "severity": "error", "score_str": "--"}
FG_SUS = {"source": "FortiGuard", "verdict": "suspicious", "severity": "warning", "score_str": "--"}
FG_UNRATED = {"source": "FortiGuard", "verdict": "unrated", "severity": "info", "score_str": "--"}


def _reg(*findings):
    return {f"tu{i}": {"name": "run_op", "ok": True, "finding": f,
                       "args": {"connector": "virustotal" if f["source"] == "VirusTotal" else "fortinet-fortiguard-ioc",
                                "op": "query_ip" if f["source"] == "VirusTotal" else "ioc_search", "params": {"value": EXT}}}
            for i, f in enumerate(findings)}


def _policy(floor=FLOOR):
    ev = {"cites_tool_kind": "enrichment"}
    if floor is not None:
        ev["corroboration"] = floor
    p, err = parse_policy({"version": 1, "enabled": True, "mode": "enforce", "rules": [{
        "id": "block-external-ip", "action": {"connector": "fortigate-firewall", "op": "block_ip_new"},
        "when": {"verdict": {"disposition": ["true_positive"], "min_confidence": 0.8},
                 "target": {"kind": "ip", "external_only": True}, "evidence": ev}}]})
    assert err is None, err
    return p


@pytest.fixture(autouse=True)
def _tier(monkeypatch):
    from fsr_playbooks.llm import tools as T
    monkeypatch.setattr(T, "_tier_for_run_op", lambda args: 1)


def _run(*findings, floor=FLOOR):
    call = {"tool": "emit_action_card", "connector": "fortigate-firewall", "op": "block_ip_new",
            "args": {"ip_addresses": EXT}}
    v = {"id": "v1", "disposition": "true_positive", "confidence": 0.9, "findings": []}
    return evaluate(_policy(floor), call, verdicts=[v], registry=_reg(*findings), counter=None)


@pytest.mark.parametrize("findings,acts", [
    ((FG_MAL,), True),                       # vendor's own malicious rating
    ((FG_CAT,), True),
    ((_vt(3), FG_UNRATED), False),           # the real miss: VT 3, FortiGuard Not Rated
    ((_vt(4), FG_SUS), False),               # below the VirusTotal floor of 5
    ((_vt(5), FG_SUS), True),                # two sources agree
    ((_vt(7),), False),                      # one source alone
    ((_vt(9), _vt(12)), False),              # same source twice is one source
    ((_vt(7), FG_UNRATED), False),
])
def test_floor(findings, acts):
    d = _run(*findings)
    assert (d["outcome"] == "would_act") is acts, d["failed"]


def test_unreadable_score_fails_closed():
    bad = {**_vt(9), "score_str": "--"}
    d = _run(bad, FG_SUS)
    assert d["outcome"] == "would_not_act"
    assert any("VirusTotal" in f and "below" in f for f in d["failed"])


def test_reason_is_plain_words():
    d = _run(_vt(3), FG_UNRATED)
    assert any("not corroborated" in f and "VirusTotal 3/92" in f for f in d["failed"]), d["failed"]


def test_without_the_floor_old_behaviour_holds():
    assert _run(_vt(3), floor=None)["outcome"] == "would_act"


def test_unknown_floor_key_does_not_parse():
    _, err = parse_policy({"rules": [{"id": "x", "action": {"op": "o", "connector": "c"},
        "when": {"verdict": {"disposition": ["true_positive"], "min_confidence": 0.5},
                 "evidence": {"corroboration": {"bogus": 1}}}}]})
    assert err
