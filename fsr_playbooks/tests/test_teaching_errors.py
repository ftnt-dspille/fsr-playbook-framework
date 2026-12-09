"""WS3 -- input-field compiler errors cite the allowed set + nearest match.

A deliberately wrong field kind, formType, or visible_when operator/field must
produce a one-line error the agent can self-correct from: it names the valid
set and, when the typo is close, the single best candidate (difflib). These
assertions pin the nearest-match ("did you mean ...") behaviour so it does not
silently regress.
"""
from __future__ import annotations

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler.pipeline import compile_yaml


def _compile(text: str):
    return compile_yaml(text, default_db_path())


def _start(inputs_block: str) -> str:
    return f"""
collection: Probe
playbooks:
  - name: Probe
    parameters: {{x: string}}
    steps:
      - name: Start
        type: start
        module: alerts
        button_label: Probe
        requires_record: false
        inputs:
{inputs_block}        next: Done
      - name: Done
        type: end
"""


def _errs(r):
    return r.errors


# --- friendly kind: nearest match (already present; pin it) ------------------

def test_unknown_kind_suggests_nearest():
    r = _compile(_start("          - {name: f, kind: integ}\n"))
    assert not r.ok
    e = next(e for e in r.errors if "`inputs[].kind` must be one of" in e.message)
    assert e.near == "integer"
    assert "did you mean 'integer'?" in (e.suggestion or "")


# --- raw inputVariables formType: nearest match (new) ------------------------

def test_raw_formtype_suggests_nearest():
    # The raw inputVariables escape hatch -- a bad formType should still teach.
    r = _compile("""
collection: Probe
playbooks:
  - name: Probe
    parameters: {x: string}
    steps:
      - name: Start
        type: start
        module: alerts
        button_label: Probe
        requires_record: false
        inputVariables:
          - {name: f, formType: integr}
        next: Done
      - name: Done
        type: end
""")
    e = next(e for e in r.errors if "formType" in e.message and "f" in e.message)
    assert e.near == "integer"
    assert "did you mean 'integer'?" in (e.suggestion or "")
    assert "one of:" in (e.suggestion or "")


# --- visible_when operator: nearest match (new) ------------------------------

def test_visible_when_bad_operator_suggests_nearest():
    r = _compile(_start(
        "          - {name: scenario, kind: select, options: [A, B]}\n"
        "          - {name: ip, kind: text, visible_when: {field: scenario, equals: A}}\n"
    ))
    assert not r.ok
    e = next(e for e in r.errors if "needs exactly" in e.message)
    assert e.near == "eq"
    assert "did you mean 'eq'?" in e.message


# --- visible_when undeclared field: nearest match (new) ----------------------

def test_visible_when_undeclared_field_suggests_nearest():
    r = _compile(_start(
        "          - {name: scenario, kind: select, options: [A, B]}\n"
        "          - {name: ip, kind: text, visible_when: {field: scenaro, eq: A}}\n"
    ))
    e = next(e for e in r.errors if "will stay hidden" in e.message)
    assert e.near == "scenario"
    assert "did you mean 'scenario'?" in e.message
    assert "declared inputs:" in (e.suggestion or "")
