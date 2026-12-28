"""Triggering tests for four checks that had none (lab-task #228):
jinja_now_undefined, branch_target_missing, op_param_unknown, no_effect_step.
Each has a positive case (the check fires) and a negative case (it does not).
"""
from __future__ import annotations

from fsr_playbooks.compiler.ir import Collection
from fsr_playbooks.compiler.parser import parse_yaml as _parse
from fsr_playbooks.compiler.typed_walker import walk_playbook
from fsr_playbooks.mcp_server.tools_verify import (
    _per_step_schema_checks,
    verify_playbook,
)


def parse_yaml(text: str):
    coll, errs = _parse(text)
    assert coll is not None, errs
    return coll


def _codes(r, key):
    return [f["code"] for f in r.get(key) or []]


def _all_codes(r):
    return _codes(r, "required_fixes") + _codes(r, "warnings")


def _pb(steps: str) -> str:
    return f"""
collection: C
playbooks:
  - name: P
    steps:
      - name: Start
        type: start
        next: S
{steps}
"""


SET_VAR = """      - name: S
        type: set_variable
        vars:
          x: "{expr}"
"""


# --- jinja_now_undefined: now() is not defined on FortiSOAR 8.0.1 (the step fails CS-WF-5) --

def test_jinja_now_undefined_is_an_error_from_the_walker():
    res = walk_playbook(parse_yaml(_pb(SET_VAR.format(expr="{{ now() }}"))))
    d = [x for x in res.diagnostics if x.code == "jinja_now_undefined"]
    assert d and d[0].severity == "error"


def test_now_blocks_verify_earlier_as_bad_var_reference():
    # verify stops on now() at the compile stage (bad_var_reference) before the walker's
    # jinja_now_undefined is reached; either way the push is blocked.
    r = verify_playbook(_pb(SET_VAR.format(expr="{{ now() }}")))
    assert r["ready_to_push"] is False
    assert "bad_var_reference" in _codes(r, "required_fixes")


def test_arrow_utcnow_does_not_trigger_now_undefined():
    r = verify_playbook(_pb(SET_VAR.format(expr="{{ arrow.utcnow().int_timestamp }}")))
    assert "jinja_now_undefined" not in _all_codes(r)


# --- branch_target_missing: the walker is asked for a playbook that is not there ------------

def test_branch_target_missing_for_an_unknown_playbook():
    res = walk_playbook(Collection(name="C", playbooks=[]), "Nope")
    assert [d.code for d in res.diagnostics] == ["branch_target_missing"]
    assert "Nope" in res.diagnostics[0].message


# --- op_param_unknown: an operation the connector does not have -----------------------------

CONN = """      - name: S
        type: connector
        connector: cyops_utilities
        operation: {op}
        config: ""
        params: {{}}
"""


def test_op_param_unknown_for_a_misspelled_operation():
    fixes = _per_step_schema_checks(parse_yaml(_pb(CONN.format(op="get_macro_lisst"))))
    hits = [f for f in fixes if f["code"] == "op_param_unknown"]
    assert hits, [f["code"] for f in fixes]
    assert "get_macro_list" in hits[0]["message"]  # the near-match is offered
    assert hits[0]["severity"] == "error"


def test_real_operation_has_no_op_param_unknown():
    fixes = _per_step_schema_checks(parse_yaml(_pb(CONN.format(op="get_macro_list"))))
    assert "op_param_unknown" not in [f["code"] for f in fixes]


def test_misspelled_operation_blocks_verify_earlier_as_unknown_operation():
    # verify stops at compile (unknown_operation) before the per-step schema check runs.
    r = verify_playbook(_pb(CONN.format(op="get_macro_lisst")))
    assert r["ready_to_push"] is False
    assert "unknown_operation" in _codes(r, "required_fixes")


# --- no_effect_step: enriches but never writes or acts ------------------------------------

def test_no_effect_step_when_nothing_is_written():
    steps = (SET_VAR.format(expr="{{ 1 }}").replace("      - name: S", "      - name: S")
             + """        next: T
      - name: T
        type: set_variable
        vars:
          y: "{{ vars.x }}"
""")
    r = verify_playbook(_pb(steps))
    assert "no_effect_step" in _codes(r, "warnings")


def test_trivial_playbook_has_no_no_effect_step():
    r = verify_playbook(_pb(SET_VAR.format(expr="{{ 1 }}")))
    assert "no_effect_step" not in _all_codes(r)
