"""Bracket-subscript step references are coerced to the dotted underscored form.

FSR keys a step's output under its underscored name for the dotted spelling
only: `vars.steps['Get_Joke']` renders empty at runtime while
`vars.steps.Get_Joke` renders the value (verified on a live run). The compiler
now rewrites every bracket step key that names a step in the playbook, so the
author's intent ships working, and reports each rewrite.
"""
from __future__ import annotations

import json

import pytest
import yaml

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.decompiler import decompile_to_yaml
from fsr_playbooks.compiler.step_bracket_refs import normalize_step_bracket_refs


def _pb(ref: str, *, extra: str = "") -> str:
    return f"""collection: Bracket Refs
visible: true
playbooks:
  - name: Bracket Ref Probe
    steps:
      - name: Start
        type: start
        next: Get Joke
      - name: Get Joke
        type: connector
        connector: cyops_utilities
        operation: get_macro_list
        config: ""
        params: {{}}
        next: Read Form
      - name: Read Form
        type: set_variable
        vars:
          joke_value: {json.dumps(ref)}
{extra}        next: Done
      - name: Done
        type: end
"""


def _template(res) -> str:
    """Every Jinja string the compiled workflow ships to FSR, as one blob."""
    return json.dumps(res.fsr_json)


def _warnings(res) -> list[str]:
    return [e.message for e in res.errors if e.severity == "warning" and "bracket" in e.message]


@pytest.mark.parametrize("ref", [
    "{{ vars.steps['Get_Joke'].data }}",
    '{{ vars.steps["Get_Joke"].data }}',
    "{{ vars['steps']['Get_Joke'].data }}",
    "{{ vars.steps['Get Joke'].data }}",
])
def test_bracket_key_is_coerced_to_dotted_underscored(ref):
    res = compile_yaml(_pb(ref), default_db_path())
    assert res.ok, [e.message for e in res.errors if e.severity != "warning"]
    text = _template(res)
    assert "vars.steps.Get_Joke.data" in text
    assert "vars.steps[" not in text and "steps['Get" not in text
    assert _warnings(res), "each coercion is reported"


def test_bracket_on_result_path_is_kept_and_key_coerced():
    res = compile_yaml(_pb("{{ vars.steps['Get Joke']['data'] }}"), default_db_path())
    assert res.ok
    assert "vars.steps.Get_Joke['data']" in _template(res)


def test_dotted_form_is_untouched_and_silent():
    res = compile_yaml(_pb("{{ vars.steps.Get_Joke.data }}"), default_db_path())
    assert res.ok
    assert not _warnings(res)


def test_unknown_bracket_key_is_left_for_the_validator():
    res = compile_yaml(_pb("{{ vars.steps['No Such Step'].data }}"), default_db_path())
    assert not res.ok
    assert any("No Such Step" in e.message for e in res.errors if e.severity != "warning")


def test_normalizer_rewrites_for_each_and_nested_arguments():
    from fsr_playbooks.compiler.ir import Collection, Playbook, Step

    pb = Playbook(name="P", steps=[
        Step(id="get_joke", type="set_variable", name="Get Joke"),
        Step(id="loop", type="set_variable", name="Loop", for_each={
            "item": "{{ vars.steps['Get Joke'].list }}",
        }, arguments={"vars": {"a": ["{{ vars.steps['Get Joke'].x }}"]}}),
    ])
    coll = Collection(name="C", playbooks=[pb])
    fixes = normalize_step_bracket_refs(coll)
    assert pb.steps[1].for_each["item"] == "{{ vars.steps.Get_Joke.list }}"
    assert pb.steps[1].arguments["vars"]["a"][0] == "{{ vars.steps.Get_Joke.x }}"
    assert len(fixes) == 2


def test_round_trip_keeps_dotted_form_after_decompile():
    res = compile_yaml(_pb("{{ vars.steps['Get Joke'].data }}"), default_db_path())
    assert res.ok
    doc = yaml.safe_load(decompile_to_yaml(res.fsr_json, default_db_path()))
    steps = {s["name"]: s for s in doc["playbooks"][0]["steps"]}
    assert steps["Read Form"]["vars"]["joke_value"] == "{{ vars.steps.Get_Joke.data }}"
    # Recompiling the decompiled YAML is clean and yields the same reference.
    again = compile_yaml(yaml.safe_dump(doc), default_db_path())
    assert again.ok
    assert not _warnings(again)
    assert "vars.steps.Get_Joke.data" in _template(again)
