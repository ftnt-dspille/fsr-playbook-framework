"""Friendly `inputs:` compiles to the same input forms on a record-action start
step as on a manual_input step, for every field kind.

The Execute dialog draws each field from its formType, binds it through
`vars.request.data`, and FSR stores a picklist or lookup field's choices in its
dataSource. Each shape asserted here matches one captured from a live 8.0.1
playbook (see docs/AUTHORING.md, "Manual-trigger inputs").
"""
from __future__ import annotations

import json

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler.pipeline import compile_yaml


def _start(inputs_block: str, extra: str = "", module: bool = True) -> str:
    mod = "        module: alerts\n" if module else ""
    return f"""
collection: Probe
playbooks:
  - name: Probe
    parameters: {{x: string}}
    steps:
      - name: Start
        type: start
{mod}        button_label: Probe
        requires_record: false
{inputs_block}{extra}        next: Done
      - name: Done
        type: end
"""


def _compile(text: str):
    return compile_yaml(text, default_db_path())


def _start_args(r) -> dict:
    assert r.ok, [e.message for e in r.errors]
    steps = r.compiled_json()["data"][0]["workflows"][0]["steps"]
    return next(s for s in steps if s["name"] == "Start")["arguments"]


def _ivs(r) -> dict:
    return {iv["name"]: iv for iv in _start_args(r)["inputVariables"]}


def _form(inputs_yaml: str):
    return _ivs(_compile(_start(f"        inputs:\n{inputs_yaml}")))


# --- start-trigger inputs: ---------------------------------------------------

def test_start_inputs_expand_to_input_variables():
    ivs = _form(
        "          - {name: scenario, kind: select, options: [SSH, RDP]}\n"
        "          - {name: owner, kind: lookup, module: people}\n"
        "          - {name: sev, kind: picklist, picklist: Severity}\n"
        "          - {name: note, kind: text}\n"
    )
    assert set(ivs) == {"scenario", "owner", "sev", "note"}
    assert ivs["note"]["formType"] == "text"


def test_start_inputs_emit_the_params_mapping_each_field_reads():
    r = _compile(_start(
        "        inputs:\n"
        "          - {name: scenario, kind: select, options: [SSH, RDP]}\n"
        "          - {name: owner, kind: lookup, module: people}\n"
        "          - {name: sev, kind: picklist, picklist: Severity}\n"
        "          - {name: note, kind: text}\n"))
    params = _start_args(r)["step_variables"]["input"]["params"]
    assert params == {
        "scenario": '{{vars.request.data["scenario"]}}',
        "owner": '{{vars.request.data["owner"]}}',
        "sev": '{{vars.request.data["sev"]}}',
        "note": '{{vars.request.data["note"]}}',
    }


def test_select_is_a_dynamic_list_that_submits_a_plain_value():
    iv = _form("          - {name: scenario, kind: select, options: [SSH, RDP], default: SSH, required: true}\n")["scenario"]
    assert (iv["formType"], iv["dataType"], iv["type"]) == ("dynamicList", "dynamicList", "array")
    assert iv["options"] == ["SSH", "RDP"]
    assert iv["defaultValue"] == "SSH"
    assert iv["required"] is True and iv["requiredCondition"] == "required"
    assert iv["collection"] is False
    assert iv["templateUrl"] == "app/components/form/fields/dynamicList.html"


def test_select_passes_no_visibility_or_data_source_keys():
    iv = _form("          - {name: scenario, kind: select, options: [SSH]}\n")["scenario"]
    assert "visibilityQuery" not in iv and "_addVisibilityConditions" not in iv
    assert "dataSource" not in iv


def test_multiselect_is_a_dynamic_list_with_collection_true():
    iv = _form("          - {name: tags, kind: multiselect, options: [a, b]}\n")["tags"]
    assert iv["formType"] == "dynamicList"
    assert iv["collection"] is True
    assert iv["title"] == "Multi Select"


def test_picklist_compiles_to_a_picklist_data_source():
    iv = _form("          - {name: sev, kind: picklist, picklist: Severity}\n")["sev"]
    assert (iv["formType"], iv["dataType"], iv["type"]) == ("picklist", "picklist", "picklists")
    assert iv["dataSource"] == {
        "model": "picklists",
        "query": {
            "sort": [{"field": "orderIndex", "direction": "ASC"}],
            "logic": "AND",
            "filters": [{"field": "listName__name", "value": "Severity", "operator": "eq"}],
        },
    }
    assert "picklist" not in iv  # FSR stores the binding as the dataSource, not a bare key


def test_multiselectpicklist_is_a_collection_over_the_same_data_source():
    iv = _form("          - {name: sevs, kind: multiselectpicklist, picklist: Severity}\n")["sevs"]
    assert (iv["formType"], iv["dataType"]) == ("multiselectpicklist", "multiselectpicklist")
    assert iv["collection"] is True
    assert iv["templateUrl"] == "app/components/form/fields/typeahead.multiselect.html"
    assert iv["dataSource"]["query"]["filters"][0]["value"] == "Severity"


def test_picklist_without_a_name_is_an_error():
    r = _compile(_start("        inputs:\n          - {name: sev, kind: picklist}\n"))
    assert not r.ok
    assert any("needs `picklist: <name>`" in e.message for e in r.errors)


def test_lookup_compiles_to_a_module_data_source():
    iv = _form("          - {name: owner, kind: lookup, module: people}\n")["owner"]
    assert (iv["formType"], iv["dataType"]) == ("lookup", "lookup")
    assert iv["type"] == "people"
    assert iv["dataSource"] == {"model": "people"}


def test_lookup_without_a_module_is_an_error():
    r = _compile(_start("        inputs:\n          - {name: owner, kind: lookup}\n"))
    assert not r.ok
    assert any("needs `module:" in e.message for e in r.errors)


def test_text_family_and_numeric_kinds():
    ivs = _form(
        "          - {name: note, kind: textarea}\n"
        "          - {name: host, kind: domain}\n"
        "          - {name: ip, kind: ipv4}\n"
        "          - {name: count, kind: integer}\n"
        "          - {name: ratio, kind: decimal}\n"
        "          - {name: flag, kind: checkbox}\n"
    )
    assert ivs["note"]["formType"] == "textarea"
    assert ivs["host"]["formType"] == "domain" and ivs["host"]["dataType"] == "text"
    assert ivs["ip"]["formType"] == "ipv4"
    assert (ivs["count"]["formType"], ivs["count"]["type"]) == ("integer", "integer")
    assert (ivs["ratio"]["formType"], ivs["ratio"]["type"]) == ("decimal", "number")
    assert (ivs["flag"]["formType"], ivs["flag"]["type"]) == ("checkbox", "boolean")


def test_datetime_is_an_epoch_integer_field():
    iv = _form("          - {name: when, kind: datetime}\n")["when"]
    assert (iv["formType"], iv["dataType"], iv["type"]) == ("datetime", "datetime", "integer")


def test_email_template_field_has_the_corpus_default():
    iv = _form("          - {name: mail, kind: emailTemplate}\n")["mail"]
    assert (iv["formType"], iv["dataType"], iv["type"]) == ("emailTemplate", "emailTemplate", "string")
    assert iv["templateUrl"] == "app/components/form/fields/emailTemplate.html"
    assert iv["defaultValue"] == {"content": "", "selectedTemplate": None, "subject": None}


def test_file_field_offers_the_files_data_source():
    iv = _form("          - {name: att, kind: file}\n")["att"]
    assert iv["formType"] == "file" and iv["dataSource"] == {"model": "files"}


def test_label_and_required_pass_through_on_a_start_input():
    iv = _form("          - {name: count, kind: integer, label: How many, required: true}\n")["count"]
    assert iv["label"] == "How many"
    assert iv["required"] is True


def test_unknown_kind_is_an_error_with_a_suggestion():
    r = _compile(_start("        inputs:\n          - {name: x, kind: slider}\n"))
    assert not r.ok
    assert any("`inputs[].kind` must be one of" in e.message for e in r.errors)


def test_missing_kind_defaults_to_text_like_trigger_inputs():
    # A plain input with no kind is a text field, the same default the trigger
    # inputVariables path applies (the documented {name: x} shorthand used to be
    # rejected for `inputs:` while it worked for start-step inputs).
    iv = _form("          - {name: note}\n")["note"]
    assert iv["formType"] == "text" and iv["dataType"] == "text"
    assert iv["requiredCondition"] == "notrequired"
    # A defaulted text field whose name clearly wants a stricter kind still gets the hint.
    r = _compile(_start("        inputs:\n          - {name: source_ip_address}\n"))
    assert any("source_ip_address" in e.message and "ipv4" in e.message for e in r.errors)


# --- visible_when: ------------------------------------------------------------

def test_visible_when_single_condition_compiles_to_a_visibility_query():
    ivs = _form(
        "          - {name: scenario, kind: select, options: [Random, Specify]}\n"
        "          - {name: attacker_ip, kind: ipv4, visible_when: {field: scenario, eq: Specify}}\n"
    )
    iv = ivs["attacker_ip"]
    assert iv["_addVisibilityConditions"] is True
    assert iv["visibilityQuery"] == {
        "sort": [], "limit": 30, "logic": "AND",
        "filters": [{"field": "scenario", "operator": "eq", "value": "Specify"}],
    }


def test_visible_when_list_is_anded():
    ivs = _form(
        "          - {name: scenario, kind: select, options: [SSH, RDP, Web]}\n"
        "          - {name: flag, kind: checkbox}\n"
        "          - {name: cond, kind: text, visible_when: [{field: flag, eq: true}, {field: scenario, in: [SSH, RDP]}]}\n"
    )
    q = ivs["cond"]["visibilityQuery"]
    assert q["logic"] == "AND"
    assert q["filters"] == [
        {"field": "flag", "operator": "eq", "value": True},
        {"field": "scenario", "operator": "in", "value": ["SSH", "RDP"]},
    ]


def test_visible_when_explicit_or_logic():
    ivs = _form(
        "          - {name: scenario, kind: select, options: [SSH, RDP]}\n"
        "          - {name: a, kind: text, visible_when: {logic: OR, conditions: [{field: scenario, eq: SSH}, {field: scenario, eq: RDP}]}}\n"
    )
    assert ivs["a"]["visibilityQuery"]["logic"] == "OR"
    assert len(ivs["a"]["visibilityQuery"]["filters"]) == 2


def test_visible_when_every_comparison_operator_is_supported():
    cases = {"eq": "Specify", "neq": "Specify", "lt": 3, "lte": 3, "gt": 3, "gte": 3,
             "in": ["SSH", "RDP"], "nin": ["SSH", "RDP"]}
    for op, val in cases.items():
        ivs = _form(
            "          - {name: scenario, kind: text}\n"
            f"          - {{name: f, kind: text, visible_when: {{field: scenario, {op}: {json.dumps(val)}}}}}\n"
        )
        assert ivs["f"]["visibilityQuery"]["filters"] == [
            {"field": "scenario", "operator": op, "value": val}]


def test_visible_when_isnull_operator():
    ivs = _form(
        "          - {name: scenario, kind: text}\n"
        "          - {name: f, kind: text, visible_when: {field: scenario, isnull: true}}\n"
    )
    assert ivs["f"]["visibilityQuery"]["filters"] == [
        {"field": "scenario", "operator": "isnull", "value": None}]


def test_visible_when_list_operator_needs_a_list():
    r = _compile(_start(
        "        inputs:\n"
        "          - {name: scenario, kind: text}\n"
        "          - {name: f, kind: text, visible_when: {field: scenario, in: SSH}}\n"))
    assert not r.ok
    assert any("needs a list of values" in e.message for e in r.errors)


def test_visible_when_needs_exactly_one_operator():
    r = _compile(_start(
        "        inputs:\n"
        "          - {name: scenario, kind: text}\n"
        "          - {name: f, kind: text, visible_when: {field: scenario, eq: a, neq: b}}\n"))
    assert not r.ok
    assert any("exactly one operator" in e.message for e in r.errors)


def test_visible_when_unknown_operator_is_an_error():
    r = _compile(_start(
        "        inputs:\n"
        "          - {name: scenario, kind: text}\n"
        "          - {name: f, kind: text, visible_when: {field: scenario, contains: a}}\n"))
    assert not r.ok
    assert any("exactly one operator" in e.message for e in r.errors)


def test_visible_when_reading_an_undeclared_input_warns():
    r = _compile(_start(
        "        inputs:\n"
        "          - {name: f, kind: text, visible_when: {field: missing, eq: a}}\n"))
    assert r.ok
    assert any("is not an input of this form" in w.message for w in r.warnings)


# --- both declaration styles, and their guards ---------------------------------

def test_raw_input_variables_still_works_on_a_start_step():
    ivs = _ivs(_compile(_start("        inputVariables:\n          - {name: x, formType: integer}\n")))
    assert ivs["x"]["formType"] == "integer"


def test_inputs_and_input_variables_together_is_an_error():
    r = _compile(_start(
        "        inputs:\n          - {name: a, kind: text}\n"
        "        inputVariables:\n          - {name: b}\n"))
    assert not r.ok
    assert any("not both" in e.message for e in r.errors)


def test_inputs_on_a_designer_start_without_a_module_is_an_error():
    r = _compile(_start("        inputs:\n          - {name: a, kind: text}\n", module=False))
    assert not r.ok
    assert any("needs `module:`" in e.message for e in r.errors)


# --- manual_input shares the same expansion ------------------------------------

def test_manual_input_gets_the_same_dynamic_list_and_picklist_shapes():
    src = """
collection: Probe
playbooks:
  - name: Probe
    parameters: {x: string}
    steps:
      - name: Start
        type: start
        next: Ask
      - name: Ask
        type: manual_input
        title: Pick
        options:
          - {display: Go, next: Done}
        inputs:
          - {name: scenario, kind: select, options: [SSH, RDP]}
          - {name: sev, kind: picklist, picklist: Severity}
          - {name: f, kind: text, visible_when: {field: scenario, eq: SSH}}
        next: Done
      - name: Done
        type: end
"""
    r = _compile(src)
    assert r.ok, [e.message for e in r.errors]
    steps = r.compiled_json()["data"][0]["workflows"][0]["steps"]
    ask = next(s for s in steps if s["name"] == "Ask")
    ivs = {iv["name"]: iv for iv in ask["arguments"]["input"]["schema"]["inputVariables"]}
    assert ivs["scenario"]["formType"] == "dynamicList"
    assert ivs["sev"]["dataSource"]["query"]["filters"][0]["value"] == "Severity"
    assert ivs["f"]["_addVisibilityConditions"] is True
