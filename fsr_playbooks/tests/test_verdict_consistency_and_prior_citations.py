"""Q10: a verdict must not contradict itself, and a finding that rests on an
earlier turn's read can cite that read.

Live, on an ongoing tunnel outage (six flaps in the monitor export, 42 users
offline), one run delivered "BENIGN, HIGH SEVERITY" and, in the handover turn,
cited findings that came from the gate event log with the one call that turn
made (the record read), because the registry held only this turn's calls.

Both checks decide on structure: two enum fields of the payload, and which
tool calls exist (the `[evidence id: ...]` marker on a replayed tool result).
Nothing here reads the model's prose.
"""
from __future__ import annotations

import pytest

from fsr_playbooks.llm._loop_helpers import evidence_id_line, prior_evidence
from fsr_playbooks.llm.provider import Message
from fsr_playbooks.mcp_server import _citation_validator as cv
from fsr_playbooks.mcp_server.tools_emit import emit_verdict

RECORD = {"name": "Branch VPN tunnel down", "sourcedata": "6 flaps, 42 users offline"}


@pytest.fixture()
def ev():
    e = cv.TurnEvidence()
    cv.set_turn_evidence(e)
    cv.register_tool_result("rec1", "get_record", True, {"iri": "/api/3/alerts/x"}, RECORD)
    yield e
    cv.set_turn_evidence(None)


def _verdict(disposition, severity, evidence=("rec1",), **kw):
    return emit_verdict(
        disposition=disposition, severity=severity, confidence=kw.pop("confidence", 0.75),
        summary="An ongoing outage.", unknowns=["why the selector changed"],
        findings=[{"claim": "the export lists six flaps", "evidence": list(evidence)}], **kw)


# ---------------------------------------------------------------- contradiction
@pytest.mark.parametrize("disposition", ["benign", "false_positive"])
@pytest.mark.parametrize("severity", ["high", "critical"])
def test_a_harmless_disposition_at_high_severity_is_refused_once(ev, disposition, severity):
    r = _verdict(disposition, severity)
    assert r["ok"] is False and r["code"] == "verdict_contradiction"
    assert disposition in r["message"] and severity in r["message"]
    assert ev.contradiction_refusals() == 1


def test_the_repeat_is_held_not_rewritten_to_either_side(ev):
    assert _verdict("benign", "high")["ok"] is False
    r = _verdict("benign", "high")
    assert r["ok"] is True
    card = r["card"]
    assert card["disposition"] == "needs_more_info"
    assert card["severity"] == "high"          # the severity is the model's, untouched
    assert any("one of the two is wrong" in u for u in card["unknowns"])


def test_the_held_verdict_is_not_also_refused_as_undecided(ev):
    # The undecided check refuses a needs_more_info on complete evidence once;
    # a hold we made ourselves must not bounce back into it.
    _verdict("benign", "high")
    assert _verdict("benign", "high", confidence=0.9)["ok"] is True


@pytest.mark.parametrize("disposition,severity", [
    ("benign", "medium"), ("benign", "low"), ("false_positive", "info"),
    ("suspicious", "high"), ("true_positive", "critical")])
def test_every_other_pair_is_untouched(ev, disposition, severity):
    r = _verdict(disposition, severity)
    assert r["ok"] is True, r
    assert r["card"]["disposition"] == disposition
    assert ev.contradiction_refusals() == 0


def test_the_contract_the_model_reads_says_it():
    from fsr_playbooks.mcp_server.tools_emit import verdict_contract
    assert "benign and false_positive carry medium or lower" in verdict_contract()


def test_the_counter_survives_a_suspended_session(ev):
    _verdict("benign", "high")
    again = cv.TurnEvidence.from_dict(ev.to_dict())
    assert again.contradiction_refusals() == 1


# ------------------------------------------------------------ prior-turn citations
def _history():
    """Turn 1 read the record and the gate log; the replayed pair carries the
    evidence marker exactly as the loop wrote it."""
    args = {"connector": "fortigate-firewall", "op": "get_system_events"}
    return [
        Message(role="user", content="Why is the branch tunnel flapping?"),
        Message(role="assistant", content=[
            {"type": "tool_use", "id": "gate1", "name": "run_op", "input": args},
            {"type": "tool_use", "id": "bad1", "name": "run_op", "input": args}]),
        Message(role="user", content=[
            {"type": "tool_result", "tool_use_id": "gate1",
             "content": evidence_id_line("gate1", "run_op", args, True) + "{...}"},
            {"type": "tool_result", "tool_use_id": "bad1",
             "content": evidence_id_line("bad1", "run_op", args, False) + "error"}]),
        Message(role="user", content="Write me the handover."),
    ]


def test_replayed_successful_calls_are_the_prior_evidence():
    prior = prior_evidence(_history())
    assert set(prior) == {"gate1"}                       # the failed call carries no marker
    assert prior["gate1"]["name"] == "run_op"
    assert prior["gate1"]["args"]["op"] == "get_system_events"


def test_a_marker_that_names_another_id_is_not_trusted():
    h = _history()
    h[2].content[0]["content"] = "[evidence id: other]\n{...}"
    assert prior_evidence(h) == {}


def test_a_finding_can_cite_an_earlier_turns_read(ev):
    # Without the prior ids the handover turn could only cite "rec1", the one
    # call it made, for a claim that came from the gate log.
    assert _verdict("suspicious", "high", evidence=("gate1",))["ok"] is False
    ev.add_prior(prior_evidence(_history()))
    r = _verdict("suspicious", "high", evidence=("gate1",))
    assert r["ok"] is True and r["card"]["findings"][0]["evidence"] == ["gate1"]


def test_an_id_no_turn_ever_made_is_still_refused(ev):
    ev.add_prior(prior_evidence(_history()))
    r = _verdict("suspicious", "high", evidence=("invented",))
    assert r["ok"] is False and r["code"] == "invalid_evidence_ids"


def test_prior_calls_are_citable_and_nothing_else(ev):
    ev.add_prior(prior_evidence(_history()))
    assert "gate1" not in ev.valid_ids()      # not this turn's coverage, pivots or score
    assert cv.TurnEvidence.from_dict(ev.to_dict()).prior_ids() == ev.prior_ids()


# ------------------------------------------------- alert-record-only findings
from fsr_playbooks.llm import session_state  # noqa: E402

SUBJECT = "/api/3/alerts/6f1d2c3a-0000-4000-8000-00000000abcd"


@pytest.fixture()
def mounted(ev):
    session_state.update(autonomy_subject=SUBJECT)
    yield ev
    session_state.update(autonomy_subject=None)


def _two(ev_a, ev_b=None):
    return emit_verdict(
        disposition="suspicious", severity="high", confidence=0.7,
        summary="An ongoing outage.", unknowns=["why the selector changed"],
        findings=[{"claim": "the export lists six flaps", "evidence": list(ev_a)},
                  {"claim": "the gate logged the drop", "evidence": list(ev_b or ev_a)}])


def test_a_finding_resting_only_on_the_mounted_record_is_flagged(mounted):
    cv.register_tool_result("rec2", "get_record", True,
                            {"module": "alerts", "uuid": SUBJECT.rsplit("/", 1)[-1].upper()},
                            RECORD)
    mounted.register("rec3", "get_record", True, {"iri": SUBJECT})
    r = _two(["rec3"])
    assert r["ok"] is True, r
    assert [f.get("alert_record_only") for f in r["card"]["findings"]] == [True, True]
    assert _two(["rec2"])["card"]["findings"][0]["alert_record_only"] is True


def test_a_finding_with_a_lookup_beside_the_record_is_not_flagged(mounted):
    mounted.register("rec3", "get_record", True, {"iri": SUBJECT})
    mounted.register("gate9", "run_op", True,
                     {"connector": "fortigate-firewall", "op": "get_system_events"})
    r = _two(["rec3", "gate9"], ["gate9"])
    assert r["ok"] is True, r
    assert all("alert_record_only" not in f for f in r["card"]["findings"])


def test_a_read_of_another_record_is_a_lookup_not_the_alert(mounted):
    mounted.register("rec4", "get_record", True, {"iri": "/api/3/assets/other"})
    r = _two(["rec4"])
    assert r["ok"] is True
    assert all("alert_record_only" not in f for f in r["card"]["findings"])


def test_each_finding_is_judged_on_its_own_ids(mounted):
    mounted.register("rec3", "get_record", True, {"iri": SUBJECT})
    mounted.register("gate9", "run_op", True, {"connector": "x", "op": "y"})
    r = _two(["rec3"], ["gate9"])
    assert [f.get("alert_record_only") for f in r["card"]["findings"]] == [True, None]


def test_an_earlier_turns_read_of_the_record_counts(mounted):
    mounted.add_prior({"old1": {"name": "get_record", "ok": True, "args": {"iri": SUBJECT}}})
    r = _two(["old1"])
    assert r["ok"] is True and r["card"]["findings"][0]["alert_record_only"] is True


def test_no_mounted_record_means_no_label(ev):
    # rec1 is a get_record, but the turn has no subject: nothing to call "the alert".
    r = _verdict("suspicious", "high")
    assert r["ok"] is True and "alert_record_only" not in r["card"]["findings"][0]
