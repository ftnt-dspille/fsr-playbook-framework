"""set_variable keys with a dash or a dot are renamed to underscore names, and every
`vars.<key>` / `vars['<key>']` reference in the playbook follows (one warning per rewrite).

Live on FortiSOAR 8.0.1: `my-key` is stored as "my-key" and `{{ vars.my-key }}` fails the
readback step (CS-WF-5); `a.b` reads back empty; `vars['my-key']` works. The author meant the
name, so the compile writes the underscore name everywhere. An unsafe rename is an error.
"""
from __future__ import annotations

import json

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.ir import Collection, Playbook, Step
from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.compiler.var_key_names import normalize_var_key_names


def _pb(set_block: str, read_expr: str, extra_step: str = "") -> str:
    return f"""collection: Var Keys
visible: true
playbooks:
  - name: Var Key Probe
    steps:
      - name: Start
        type: start
        next: Make Key
      - name: Make Key
        type: set_variable
        vars:
{set_block}        next: Read Key
      - name: Read Key
        type: create_record
        module: alerts
        operation: Replace
        fields:
          name: Var Key Readback
          description: "v=[{read_expr}]"
        step_variables: []
        next: Done
{extra_step}      - name: Done
        type: end
"""


def _keys(res) -> list[str]:
    return json.dumps(res.fsr_json)


def _var_warnings(res) -> list[str]:
    return [e.message for e in res.errors
            if e.severity == "warning" and ("renamed set_variable key" in e.message
                                            or "rewrote `vars." in e.message)]


@pytest.mark.parametrize("key,read", [
    ("my-key", "{{ vars.my-key }}"),
    ("my-key", "{{ vars['my-key'] }}"),
    ("a.b", "{{ vars.a.b }}"),
    ("a.b", "{{ vars['a.b'] }}"),
])
def test_dash_or_dot_key_is_renamed_and_reference_follows(key, read):
    res = compile_yaml(_pb(f"          {key}: 7\n", read), default_db_path())
    assert res.ok, [e.message for e in res.errors if e.severity != "warning"]
    text = _keys(res)
    new = key.replace("-", "_").replace(".", "_")
    assert f'"{new}": 7' in text
    assert f'"{key}"' not in text
    assert f"vars.{new}" in text
    assert "vars.my-key" not in text and "vars.a.b" not in text and "vars['" not in text
    assert _var_warnings(res), "each rename and rewrite is reported"


def test_dotted_key_keeps_attribute_after_the_key():
    pb = Playbook(name="P", steps=[
        Step(id="make", type="set_variable", name="Make",
             arguments={"arg_list": [{"name": "a.b", "value": {"c": 1}}]}),
        Step(id="read", type="set_variable", name="Read",
             arguments={"arg_list": [{"name": "out", "value": "{{ vars.a.b.c }}"}]}),
    ])
    fixes = normalize_var_key_names(Collection(name="C", playbooks=[pb]))
    assert pb.steps[0].arguments["arg_list"][0]["name"] == "a_b"
    assert pb.steps[1].arguments["arg_list"][0]["value"] == "{{ vars.a_b.c }}"
    assert len(fixes) == 2 and all(f.severity == "warning" for f in fixes)


def test_literal_text_is_never_rewritten():
    res = compile_yaml(_pb("          my-key: 7\n", "{{ vars.my-key }}  my-key is a label"),
                       default_db_path())
    assert res.ok
    assert "my-key is a label" in _keys(res)


def test_references_to_other_names_that_share_a_prefix_are_untouched():
    # `my-key2` is not the key `my-key`: its reference must not be rewritten.
    res = compile_yaml(_pb("          my-key: 1\n", "{{ vars.my-key2 }}"), default_db_path())
    text = _keys(res)
    assert res.ok
    assert '"my_key": 1' in text
    assert "vars.my-key2" in text and "vars.my_key2" not in text


def test_underscore_keys_are_silent():
    res = compile_yaml(_pb("          my_key: 7\n", "{{ vars.my_key }}"), default_db_path())
    assert res.ok
    assert not [e for e in res.errors if "set_variable key" in e.message]


def test_decision_condition_reference_is_rewritten():
    coll, errs = parse_yaml(_pb("          is-ready: true\n", "{{ vars.is_ready }}", extra_step=""))
    assert coll is not None and not [e for e in errs if e.severity != "warning"]
    branch = Step(id="branch", type="decision", name="Branch", arguments={
        "conditions": [{"display": "yes", "condition": "{{ vars.is-ready }}", "next": "done"}]})
    pb = coll.playbooks[0]
    pb.steps.append(branch)
    fixes = normalize_var_key_names(coll)
    assert branch.arguments["conditions"][0]["condition"] == "{{ vars.is_ready }}"
    assert any("is_ready" in f.message for f in fixes)


def test_collision_with_an_existing_key_is_an_error_and_nothing_is_rewritten():
    res = compile_yaml(_pb("          my-key: 1\n          my_key: 2\n", "{{ vars.my-key }}"),
                       default_db_path())
    assert not res.ok
    blocking = [e for e in res.errors if e.severity == "error" and "dash or dot" in e.message]
    assert blocking and "already a variable" in blocking[0].message
    assert not _var_warnings(res)


def test_two_keys_mapping_to_one_name_is_an_error():
    pb = Playbook(name="P", steps=[
        Step(id="make", type="set_variable", name="Make", arguments={"arg_list": [
            {"name": "a-b", "value": 1}, {"name": "a.b", "value": 2}]}),
    ])
    fixes = normalize_var_key_names(Collection(name="C", playbooks=[pb]))
    assert any(f.severity == "error" and "maps to" in f.message for f in fixes)
    assert [it["name"] for it in pb.steps[0].arguments["arg_list"]] == ["a-b", "a.b"]


def test_dotted_key_with_a_variable_for_its_first_segment_is_an_error():
    pb = Playbook(name="P", steps=[
        Step(id="make", type="set_variable", name="Make", arguments={"arg_list": [
            {"name": "a", "value": 1}, {"name": "a.b", "value": 2}]}),
        Step(id="read", type="set_variable", name="Read", arguments={"arg_list": [
            {"name": "out", "value": "{{ vars.a.b }}"}]}),
    ])
    fixes = normalize_var_key_names(Collection(name="C", playbooks=[pb]))
    assert any(f.severity == "error" and "ambiguous" in f.message for f in fixes)
    assert pb.steps[1].arguments["arg_list"][0]["value"] == "{{ vars.a.b }}"


def test_key_that_cannot_become_an_identifier_is_an_error():
    pb = Playbook(name="P", steps=[
        Step(id="make", type="set_variable", name="Make", arguments={"arg_list": [
            {"name": "1-x", "value": 1}]}),
    ])
    fixes = normalize_var_key_names(Collection(name="C", playbooks=[pb]))
    assert any(f.severity == "error" and "not a valid variable name" in f.message for f in fixes)
