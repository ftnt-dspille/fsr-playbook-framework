"""A decision that reads a variable no step sets is a compile error, not a warning.

Live on FortiSOAR 8.0.1 (probe H15): a decision on `vars.is_reddy` (set nowhere; the
playbook sets `is_ready`) compiled clean, and the run failed at the decision with
`Condition: "" is not boolean`. A name the author guards with `| default(...)` stays a warning,
as does a misspelled name in a plain template.
"""
from __future__ import annotations

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml

_DECISION = """collection: Branch
playbooks:
  - name: Branch Probe
    steps:
      - {name: Start, type: start, next: Make ready}
      - name: Make ready
        type: set_variable
        vars:
          is_ready: true
        next: Branch
      - name: Branch
        type: decision
        conditions:
          - display: 'yes'
            when: '{{ __TEST__ }}'
            next: Mark yes
          - display: 'no'
            when: '{{ not __TEST__ }}'
            next: Mark no
      - name: Mark yes
        type: set_variable
        vars: {verdict: 'yes'}
        next: Done
      - name: Mark no
        type: set_variable
        vars: {verdict: 'no'}
        next: Done
      - {name: Done, type: end}
"""


def _decision(ref: str) -> str:
    return _DECISION.replace("__TEST__", ref)


def _undefined_errors(res):
    return [e for e in res.errors if e.severity == "error" and "is never defined" in e.message]


def test_misspelled_decision_variable_is_an_error_with_the_closest_name():
    res = compile_yaml(_decision("vars.is_reddy"), default_db_path())
    assert not res.ok
    errs = _undefined_errors(res)
    assert errs, [e.message for e in res.errors]
    assert "decision" in errs[0].message
    assert errs[0].suggestion == "did you mean vars.is_ready?"


def test_defined_decision_variable_compiles():
    res = compile_yaml(_decision("vars.is_ready"), default_db_path())
    assert res.ok, [e.message for e in res.errors if e.severity == "error"]
    assert not _undefined_errors(res)


def test_undefined_decision_variable_with_no_close_name_is_still_an_error():
    res = compile_yaml(_decision("vars.zzqq_flag"), default_db_path())
    assert not res.ok
    errs = _undefined_errors(res)
    assert errs and errs[0].suggestion and "set_variable" in errs[0].suggestion


def test_decision_name_guarded_by_default_filter_stays_a_warning():
    res = compile_yaml(_decision("vars.is_reddy | default(false)"), default_db_path())
    assert not _undefined_errors(res)
    assert any("is_reddy" in e.message and e.severity == "warning" for e in res.errors)


def test_misspelled_name_in_a_plain_template_stays_a_warning():
    text = """collection: Tpl
playbooks:
  - name: Tpl Probe
    steps:
      - {name: Start, type: start, next: Make}
      - name: Make
        type: set_variable
        vars: {is_ready: true}
        next: Write
      - name: Write
        type: create_record
        module: alerts
        operation: Replace
        fields:
          name: Tpl readback
          description: "{{ vars.is_reddy }}"
        step_variables: []
        next: Done
      - {name: Done, type: end}
"""
    res = compile_yaml(text, default_db_path())
    assert res.ok
    assert not _undefined_errors(res)
    assert any("is_reddy" in e.message and e.severity == "warning" for e in res.errors)


@pytest.mark.parametrize("ref", ["vars.is_ready", "vars.steps"])
def test_defined_or_runtime_names_never_block(ref):
    res = compile_yaml(_decision(ref), default_db_path())
    assert not _undefined_errors(res)
