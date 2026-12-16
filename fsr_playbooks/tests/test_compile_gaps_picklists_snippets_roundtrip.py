"""Compile-time checks that used to surface only at run time, and the decompile round trip.

- A `picklist('Name', ...)` whose list name is not on the box is an error with the nearest
  real name (it fails at run time as "No picklists in system with name as ...").
- A trigger filter compares a picklist field with the item's IRI; the bare label never matches.
- A code_snippet that raises ConnectionError is refused by the sandbox (a banned name).
- `is_approval: true` says it compiles to the approval gate step type.
- A published playbook decompiles to the authored form (`type: end`, the friendly `message`
  block) and that form compiles back to the same wire shape.
"""
from __future__ import annotations

import shutil
import sqlite3

import pytest

from fsr_playbooks import _catalog_meta
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.decompiler import decompile_to_yaml
from fsr_playbooks.compiler.snippet_checks import check_snippet
from fsr_playbooks.warmup import PACKAGED_SLIM_DB

_ALERT_STATUS_OPEN = "/api/3/picklists/33333333-3333-3333-3333-333333333333"
_SEVERITY_CRITICAL = "/api/3/picklists/44444444-4444-4444-4444-444444444444"


@pytest.fixture
def catalog(tmp_path):
    """A copy of the shipped catalog with alerts' picklist fields and two lists seeded."""
    path = tmp_path / "catalog.db"
    shutil.copyfile(PACKAGED_SLIM_DB, path)
    conn = sqlite3.connect(path)
    _catalog_meta.ensure_table(conn)
    conn.execute("DELETE FROM module_fields WHERE module_name='alerts'")
    conn.execute("DELETE FROM picklists WHERE list_name IN ('AlertStatus','Severity')")
    conn.executemany(
        "INSERT INTO module_fields (module_name, field_name, title, type, required, "
        "picklist_options, tooltip, picklist_name) VALUES ('alerts', ?, ?, ?, 0, NULL, NULL, ?)",
        [("name", "Name", "text", None),
         ("status", "Status", "picklists", "AlertStatus"),
         ("severity", "Severity", "picklists", "Severity")])
    conn.executemany(
        "INSERT INTO picklists (list_name, item_value, item_iri) VALUES (?,?,?)",
        [("AlertStatus", "Open", _ALERT_STATUS_OPEN),
         ("Severity", "Critical", _SEVERITY_CRITICAL)])
    conn.commit()
    conn.close()
    return path


def _stamp_instance(path):
    """Mark the catalog as warmed from a specific box, so unknown names are errors, not guesses."""
    conn = sqlite3.connect(path)
    _catalog_meta.set_(conn, "base_url_hash", "deadbeef")
    conn.commit()
    conn.close()


_PICKLIST_NAME_YAML = """\
collection: Probe Compile Gaps
visible: true
playbooks:
  - name: Probe Compile Gaps picklist
    is_active: false
    steps:
      - name: start
        type: start
        next: Pick status
      - name: Pick status
        type: set_variable
        next: end here
        vars:
          picked: "{{ 'Status' | picklist('Open') }}"
      - name: end here
        type: end
"""

_TRIGGER_YAML = """\
collection: Probe Compile Gaps trigger
visible: true
playbooks:
  - name: Probe Compile Gaps trigger
    is_active: false
    steps:
      - name: On alert create
        type: start_on_create
        next: end here
        module: alerts
        when:
          logic: AND
          filters:
            - {field: severity, op: eq, value: "%(value)s"}
      - name: end here
        type: end
"""


def _codes(result, check):
    return [e for e in result.errors if getattr(e, "check", None) == check]


def test_unknown_picklist_name_is_an_error_with_the_near_miss(catalog):
    _stamp_instance(catalog)
    result = compile_yaml(_PICKLIST_NAME_YAML, catalog)
    hits = _codes(result, "picklist_name_drift")
    assert hits, [e.message for e in result.errors]
    err = hits[0]
    assert err.severity == "error"
    assert err.near in ("AlertStatus", "TaskStatus")
    assert "'AlertStatus'" in (err.suggestion or "")
    assert not result.ok


def test_unknown_picklist_name_is_only_a_warning_on_an_unwarmed_catalog(catalog):
    result = compile_yaml(_PICKLIST_NAME_YAML, catalog)
    hits = _codes(result, "picklist_name_drift")
    assert hits and all(e.severity == "warning" for e in hits)


def test_known_picklist_name_compiles_clean(catalog):
    _stamp_instance(catalog)
    ok_yaml = _PICKLIST_NAME_YAML.replace("'Status' | picklist('Open')", "'AlertStatus' | picklist('Open')")
    result = compile_yaml(ok_yaml, catalog)
    assert not _codes(result, "picklist_name_drift")


def test_trigger_filter_comparing_a_picklist_to_its_label_is_an_error(catalog):
    _stamp_instance(catalog)
    result = compile_yaml(_TRIGGER_YAML % {"value": "Critical"}, catalog)
    hits = _codes(result, "picklist_text_compare")
    assert hits, [e.message for e in result.errors]
    assert hits[0].severity == "error"
    assert _SEVERITY_CRITICAL in (hits[0].suggestion or "")
    assert not result.ok


def test_trigger_filter_with_the_item_iri_compiles(catalog):
    _stamp_instance(catalog)
    result = compile_yaml(_TRIGGER_YAML % {"value": _SEVERITY_CRITICAL}, catalog)
    assert not _codes(result, "picklist_text_compare")


def test_find_record_query_keeps_the_lenient_label_rule(catalog):
    """Only a trigger filter is held to the IRI rule here; a query filter is not changed by it."""
    from fsr_playbooks.compiler.typed_args import FieldValueValidator

    _stamp_instance(catalog)
    conn = sqlite3.connect(catalog)
    try:
        errs: list = []
        FieldValueValidator(conn)._validate_picklist_value(
            "Critical", "Severity", "severity", "p", errs, module_name="alerts")
    finally:
        conn.close()
    assert not [e for e in errs if getattr(e, "check", None) == "picklist_text_compare"]


def test_connection_error_is_a_banned_name():
    findings = check_snippet("try:\n    print(1)\nexcept Exception as e:\n    raise ConnectionError('x')\n")
    hits = [f for f in findings if f.name == "ConnectionError"]
    assert hits and hits[0].severity == "error"
    assert "print" in hits[0].suggestion


def test_is_approval_warns_that_it_compiles_to_the_approval_gate(catalog):
    yaml_text = """\
collection: Probe Compile Gaps approval
visible: true
playbooks:
  - name: Probe Compile Gaps approval
    is_active: false
    steps:
      - name: start
        type: start
        next: Ask
      - name: Ask
        type: manual_input
        next: end here
        title: Approve?
        is_approval: true
        options:
          - {display: Yes}
          - {display: No}
      - name: end here
        type: end
"""
    result = compile_yaml(yaml_text, catalog)
    hits = _codes(result, "is_approval_legacy")
    assert hits and hits[0].severity == "warning"
    assert "ApprovalManualInput" in hits[0].message


# --- decompile round trip -------------------------------------------------------------------

_ROUND_TRIP_YAML = """\
collection: Probe Compile Gaps round trip
visible: true
playbooks:
  - name: Probe Compile Gaps round trip
    is_active: false
    parameters: [severity]
    steps:
      - name: start
        type: start
        next: Say hi
      - name: Say hi
        type: set_variable
        next: Note it
        post_comment: "hello there"
        vars:
          x: "1"
      - name: Note it
        type: set_variable
        next: Bye
        message:
          content: "needs review"
          thread: true
          record: "{{ vars.input.records[0]['@id'] }}"
        vars:
          y: "2"
      - name: Bye
        type: end
"""


def _wire_steps(fsr_json):
    """The steps as the box stores them, minus the ids and canvas positions that vary per compile."""
    out = {}
    for pb in fsr_json["data"][0]["workflows"]:
        for st in pb["steps"]:
            args = st.get("arguments") or {}
            out[st["name"]] = {
                "type": st.get("type") or st.get("stepType"),
                "connector": args.get("connector"),
                "operation": args.get("operation"),
                "message": args.get("message"),
                "vars": args.get("vars"),
            }
    return out


def test_round_trip_is_stable_and_uses_the_authored_forms(catalog):
    first = compile_yaml(_ROUND_TRIP_YAML, PACKAGED_SLIM_DB)
    assert first.ok, [e.message for e in first.errors]
    published = first.fsr_json
    back = decompile_to_yaml(published, PACKAGED_SLIM_DB)

    assert "type: end" in back
    assert "cyops_utilities" not in back
    assert "/api/3/picklists/" not in back          # the default comment type is not written out
    assert "thread: false" not in back
    assert "post_comment: hello there" in back
    assert "content: needs review" in back

    second = compile_yaml(back, PACKAGED_SLIM_DB)
    assert second.ok, [e.message for e in second.errors]
    assert _wire_steps(second.fsr_json) == _wire_steps(published)


def test_box_stored_no_op_with_empty_list_params_decompiles_as_end():
    """The box stores an empty `params` as a list after an edit; it is still the no-op `end` step."""
    from fsr_playbooks.compiler.decompiler import _decompile_step
    from fsr_playbooks.compiler.ir import Step

    step = Step(id="bye", type="connector", name="Bye",
                arguments={"connector": "cyops_utilities", "operation": "no_op", "params": []})
    out = _decompile_step(step)
    assert out["type"] == "end"
    assert "connector" not in out and "params" not in out


def test_a_reversed_picklist_filter_says_reversed_and_gives_the_right_form(catalog):
    _stamp_instance(catalog)
    rev = _PICKLIST_NAME_YAML.replace("'Status' | picklist('Open')", "'Open' | picklist('AlertStatus')")
    hits = _codes(compile_yaml(rev, catalog), "picklist_name_drift")
    assert hits and "reversed" in hits[0].message
    assert hits[0].suggestion == "write 'AlertStatus' | picklist('Open')"


def test_a_picklist_form_quoted_in_a_yaml_comment_is_not_checked(catalog):
    _stamp_instance(catalog)
    ok_yaml = _PICKLIST_NAME_YAML.replace("'Status' | picklist('Open')", "'AlertStatus' | picklist('Open')")
    commented = "# old form was: 'Open' | picklist('AlertStatus') and picklist('Nope', '@id')\n" + ok_yaml
    assert not _codes(compile_yaml(commented, catalog), "picklist_name_drift")
