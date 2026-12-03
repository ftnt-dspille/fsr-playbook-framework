"""A record-action trigger's inputs must compile to fields the Execute dialog draws.

Live-verified on 8.0 with one probe playbook per declaration shape: the Execute
dialog draws an input only when it carries `formType`. `{name: x}` -- the
shorthand AUTHORING.md documents -- used to compile verbatim, and a playbook whose
inputs all lacked formType showed in the Execute menu but did nothing when
clicked: no dialog, no run, no error. Runs started over the API still worked,
because they bypass the form, so nothing but a click in the UI ever showed it.
"""
from __future__ import annotations

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler.pipeline import compile_yaml


def _compile(input_vars: str):
    src = f"""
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
        inputVariables: {input_vars}
        next: Done
      - name: Done
        type: end
"""
    return compile_yaml(src, default_db_path())


def _inputs(r):
    assert r.ok, r.errors
    steps = r.compiled_json()["data"][0]["workflows"][0]["steps"]
    return next(s for s in steps if s["name"] == "Start")["arguments"]["inputVariables"]


def test_name_only_input_becomes_a_text_field():
    [iv] = _inputs(_compile("[{name: address_name}]"))
    assert iv["formType"] == "text"
    assert iv["dataType"] == "text" and iv["type"] == "string"
    assert iv["label"] == "Address Name"


def test_bare_string_input_is_accepted_as_a_name():
    [iv] = _inputs(_compile("[subnet]"))
    assert iv["name"] == "subnet" and iv["formType"] == "text"


def test_explicit_keys_win():
    [iv] = _inputs(_compile("[{name: n, label: Count, formType: integer, required: true}]"))
    assert iv["label"] == "Count"
    assert (iv["formType"], iv["dataType"], iv["type"]) == ("integer", "integer", "integer")
    assert iv["required"] is True


def test_the_params_mapping_still_reads_each_input():
    r = _compile("[{name: x}]")
    steps = r.compiled_json()["data"][0]["workflows"][0]["steps"]
    params = next(s for s in steps if s["name"] == "Start")["arguments"]["step_variables"]["input"]["params"]
    assert params == {"x": '{{vars.request.data["x"]}}'}


def test_an_input_without_a_name_is_an_error():
    r = _compile("[{label: Nameless}]")
    assert not r.ok
    assert any("has no `name:`" in e.message for e in r.errors)


def test_an_unknown_form_type_warns():
    r = _compile("[{name: x, formType: slider}]")
    assert r.ok
    assert any("formType 'slider'" in w.message for w in r.warnings)


def test_a_picklist_without_a_data_source_warns():
    r = _compile("[{name: x, formType: picklist}]")
    assert r.ok
    assert any("needs `dataSource:`" in w.message for w in r.warnings)
