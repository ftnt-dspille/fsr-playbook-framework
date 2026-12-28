"""Regression tests for the SLIPS rows proven live on a FortiSOAR box (fsrpb proven-slips).

Each YAML is a repro that passed fsrpb on main and failed or silently misbehaved live. The offline
rows run against the packaged slim catalog. The box-catalog rows need a warmed catalog from a
FortiSOAR box and run only when FSRPB_BOX_DB points at one (skipped otherwise).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.compiler.pipeline import compile_yaml

_SLIM_DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"
_BOX_DB = os.environ.get("FSRPB_BOX_DB", "")
needs_box = pytest.mark.skipif(not _BOX_DB or not Path(_BOX_DB).exists(),
                               reason="set FSRPB_BOX_DB to a warmed box catalog")

R01 = """\
collection: FSRPB Slip 01 Dict Items
description: for_each over dict.items (bare attribute) -- BEFORE case.
visible: true
playbooks:
  - name: FSRPB Slip 01 Dict Items
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make lookup
      - name: Make lookup
        type: set_variable
        next: Create per key
        vars:
          lookup:
            alpha: 1
            beta: 2
      - name: Create per key
        type: create_record
        for_each:
          item: "{{ vars.lookup.items }}"
          parallel: false
          condition: ""
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 01 item {{ vars.item }}"
          description: "slip 01 marker"
        step_variables: []
"""

R01B = """\
collection: FSRPB Slip 01b Dict Items Called
description: CONTROL -- same for_each over a plain list of dicts (the workaround). Should pass.
visible: true
playbooks:
  - name: FSRPB Slip 01b Dict Items Called
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make lookup
      - name: Make lookup
        type: set_variable
        next: Create per key
        vars:
          lookup:
            alpha: 1
            beta: 2
          pairs:
            - key: alpha
              value: 1
            - key: beta
              value: 2
      - name: Create per key
        type: create_record
        for_each:
          item: "{{ vars.pairs }}"
          parallel: false
          condition: ""
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 01b item {{ vars.item.key }}"
          description: "slip 01b marker"
        step_variables: []
"""

R02 = """\
collection: FSRPB Slip 02 Default Null Length
description: default('') does not replace a present null; length then fails.
visible: true
playbooks:
  - name: FSRPB Slip 02 Default Null Length
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make tags
      - name: Make tags
        type: set_variable
        next: Count tags
        vars:
          tags: null
      - name: Count tags
        type: set_variable
        next: Done
        vars:
          tag_count: "{{ vars.tags | default('') | length }}"
      - name: Done
        type: end
"""

R02B = """\
collection: FSRPB Slip 02b Default True Null Length
description: CONTROL -- default('', true) covers a present null.
visible: true
playbooks:
  - name: FSRPB Slip 02b Default True Null Length
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make tags
      - name: Make tags
        type: set_variable
        next: Count tags
        vars:
          tags: null
      - name: Count tags
        type: set_variable
        next: Done
        vars:
          tag_count: "{{ vars.tags | default('', true) | length }}"
      - name: Done
        type: end
"""

R03 = """\
collection: FSRPB Slip 03 Create Result Data Id
description: create_record result read as .data['@id'].
visible: true
playbooks:
  - name: FSRPB Slip 03 Create Result Data Id
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make alert
      - name: Make alert
        type: create_record
        next: Read id
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 03 marker"
          description: "slip 03 marker"
        step_variables: []
      - name: Read id
        type: set_variable
        next: Done
        vars:
          new_id: "{{ vars.steps.Make_alert.data['@id'] }}"
      - name: Done
        type: end
"""

R04 = """\
collection: FSRPB Slip 04 ISO Date
description: ISO string written to a datetime field (eventTime).
visible: true
playbooks:
  - name: FSRPB Slip 04 ISO Date
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make alert
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 04 marker"
          description: "slip 04 marker"
          eventTime: "2026-01-01T00:00:00Z"
        step_variables: []
      - name: Done
        type: end
"""

R05 = """\
collection: FSRPB Slip 05 Epoch Ms Date
description: epoch milliseconds written to a datetime field (eventTime).
visible: true
playbooks:
  - name: FSRPB Slip 05 Epoch Ms Date
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Set timestamp
      - name: Set timestamp
        type: set_variable
        next: Make alert
        vars:
          timestamp: 1767225600
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 05 marker"
          description: "slip 05 marker"
          eventTime: "{{ vars.timestamp * 1000 }}"
        step_variables: []
      - name: Done
        type: end
"""

R05B = """\
collection: FSRPB Slip 05b Epoch Seconds Date
description: CONTROL -- epoch seconds written to eventTime.
visible: true
playbooks:
  - name: FSRPB Slip 05b Epoch Seconds Date
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Set timestamp
      - name: Set timestamp
        type: set_variable
        next: Make alert
        vars:
          timestamp: 1767225600
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 05b marker"
          description: "slip 05b marker"
          eventTime: "{{ vars.timestamp }}"
        step_variables: []
      - name: Done
        type: end
"""

R07 = """\
collection: FSRPB Slip 07 Undefined Step Typo
description: vars.steps name typo (stepz vs steps) in a set_variable.
visible: true
playbooks:
  - name: FSRPB Slip 07 Undefined Step Typo
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make greeting
      - name: Make greeting
        type: set_variable
        next: Read greeting
        vars:
          greeting: "hello"
      - name: Read greeting
        type: set_variable
        next: Done
        vars:
          out: "{{ vars.stepz.Make_greeting.greeting }}"
      - name: Done
        type: end
"""

R10 = """\
collection: FSRPB Slip 10 Unknown Record Field
description: create_record sets a field that is not on the alerts module.
visible: true
playbooks:
  - name: FSRPB Slip 10 Unknown Record Field
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make alert
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 10 marker"
          description: "slip 10 marker"
          severity_level_bogus: "High"
        step_variables: []
      - name: Done
        type: end
"""

R11 = """\
collection: FSRPB Slip 11 Picklist Missing Value
description: create_record picklist value that does not exist on the box.
visible: true
playbooks:
  - name: FSRPB Slip 11 Picklist Missing Value
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make alert
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 11 marker"
          description: "slip 11 marker"
          severity: "Ultra Critical Bogus"
        step_variables: []
      - name: Done
        type: end
"""

R12 = """\
collection: FSRPB Slip 12 Unknown Jinja Filter
description: mistyped Jinja filter (lenght).
visible: true
playbooks:
  - name: FSRPB Slip 12 Unknown Jinja Filter
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Count
      - name: Count
        type: set_variable
        next: Done
        vars:
          n: "{{ 'abcd' | lenght }}"
      - name: Done
        type: end
"""

R13 = """\
collection: FSRPB Slip 13 Non Boolean Condition
description: decision condition renders a number/string, not a boolean.
visible: true
playbooks:
  - name: FSRPB Slip 13 Non Boolean Condition
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Set count
      - name: Set count
        type: set_variable
        next: Branch
        vars:
          count: 0
      - name: Branch
        type: decision
        conditions:
          - display: has_items
            when: "{{ vars.count }}"
            next: Branch yes
          - display: none
            when: "{{ vars.count == 0 }}"
            next: Branch no
      - name: Branch yes
        type: set_variable
        next: Done
        vars:
          verdict: "has items"
      - name: Branch no
        type: set_variable
        next: Done
        vars:
          verdict: "none"
      - name: Done
        type: end
"""

R18 = """\
collection: FSRPB Slip 18 Dict Get As Field
description: .get (and .values) used as a plain attribute on a dict, written to a record.
visible: true
playbooks:
  - name: FSRPB Slip 18 Dict Get As Field
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make lookup
      - name: Make lookup
        type: set_variable
        next: Make alert
        vars:
          lookup:
            alpha: 1
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          name: "FSRPB Slip 18 marker"
          description: "values: {{ vars.lookup.values }} get: {{ vars.lookup.get }}"
        step_variables: []
      - name: Done
        type: end
"""

R19 = """\
collection: FSRPB Slip 19 Required Record Field Missing
description: create_record omits alerts.name, a required field (verify-only check; #222 push-path probe).
visible: true
playbooks:
  - name: FSRPB Slip 19 Required Record Field Missing
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Make alert
      - name: Make alert
        type: create_record
        next: Done
        module: alerts
        operation: Replace
        fields:
          description: "slip 19 marker"
        step_variables: []
      - name: Done
        type: end
"""


R16 = """\
collection: FSRPB Slip 16 Find Datetime Primitive
description: CONTROL -- find_record filter on a datetime field sent as an ISO primitive value (live: runs).
visible: true
playbooks:
  - name: FSRPB Slip 16 Find Datetime Primitive
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Find by time
      - name: Find by time
        type: find_record
        next: Done
        module: alerts
        filters:
          - type: primitive
            field: eventTime
            value: "2026-01-01T00:00:00Z"
            operator: eq
            _operator: eq
      - name: Done
        type: end
"""

R16B = """\
collection: FSRPB Slip 16b Find Datetime Epoch
description: find_record filter on a datetime field sent as type primitive with epoch seconds (live: 400 from /api/query).
visible: true
playbooks:
  - name: FSRPB Slip 16b Find Datetime Epoch
    is_active: true
    debug: true
    steps:
      - name: trigger
        type: start
        next: Find by time
      - name: Find by time
        type: find_record
        next: Done
        module: alerts
        filters:
          - type: primitive
            field: eventTime
            value: 1767225600
            operator: eq
            _operator: eq
      - name: Done
        type: end
"""


def _box_catalog(tmp_path: Path) -> Path:
    """A warmed box catalog for the tests: the packaged DB, with the alerts module replaced by
    a small set (a required `name`, a datetime `eventTime`, a picklist), stamped as read from an
    instance so an unknown field is an error. Only `alerts` is rewritten."""
    import shutil
    import sqlite3

    from fsr_playbooks import _catalog_meta
    db = tmp_path / "box.db"
    shutil.copy(_SLIM_DB, db)
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM module_fields WHERE module_name = 'alerts'")
        c.executemany("INSERT INTO module_fields (module_name, field_name, type, required) VALUES (?,?,?,?)", [
            ("alerts", "name", "text", 1),
            ("alerts", "description", "text", 0),
            ("alerts", "eventTime", "datetime", 0),
            ("alerts", "severity_level", "picklist", 0),
        ])
        _catalog_meta.ensure_table(c)
        _catalog_meta.record_modules_warmed(c)
    return db


def _generic_catalog(tmp_path: Path) -> Path:
    """The same fields, but not stamped as read from a box (a generic catalog)."""
    import sqlite3

    db = _box_catalog(tmp_path)
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM _catalog_meta WHERE key IN ('modules_warmed_at', 'base_url_hash')")
    return db


def _errs(text, db=None):
    res = compile_yaml(text, db or _SLIM_DB)
    return [e for e in res.errors] + [w for w in res.warnings]


def _has(items, code, severity, needle):
    return any(str(e.code.value if hasattr(e.code, "value") else e.code) == code
               and e.severity == severity and needle in e.message for e in items)


@pytest.mark.parametrize("text, code, needle", [
    (R03, "bad_value", ".data"),
    (R07, "bad_value", "stepz"),
    (R12, "unknown_jinja_filter", "lenght"),
    (R13, "non_boolean_condition", "vars.count"),
])
def test_proven_slip_is_error_offline(text, code, needle):
    assert _has(_errs(text), code, "error", needle)


@pytest.mark.parametrize("text, names", [(R01, ["items"]), (R18, ["values", "get"])])
def test_dict_method_slip_is_rewritten_to_the_key(text, names):
    # Rows 01/18: an uncalled dict-method name is compiled to the key lookup (it can only
    # mean the key) and reported as a warning so the source gets fixed too.
    res = compile_yaml(text, _SLIM_DB)
    assert not [e for e in res.errors if e.severity == "error" and "METHOD" in e.message]
    blob = json.dumps(res.fsr_json) if res.fsr_json else ""
    for n in names:
        assert f'[\\"{n}\\"]' in blob, n
        assert _has(_errs(text), "bad_value", "warning", f".{n}")


def test_default_null_length_stays_a_warning_with_the_live_message():
    # Row 02: 279 working corpus uses, so a warning. The message quotes the live error.
    items = _errs(R02)
    assert _has(items, "bad_value", "warning", "default")
    assert not _has(items, "bad_value", "error", "default")
    msg = next(e for e in items if "default" in e.message).message
    assert "has no len()" in msg and "NoneType" in msg
    sug = next(e for e in items if "default" in e.message).suggestion
    assert "default('', true)" in sug


@pytest.mark.parametrize("text", [R01B, R02B, R05B, R16])
def test_control_repro_is_clean(text):
    assert not [e for e in _errs(text) if e.severity == "error"]


def test_unknown_filter_spelling_is_error_and_probed_filter_is_not(tmp_path):
    import sqlite3

    from fsr_playbooks._db import PACKAGED_SLIM_DB
    with sqlite3.connect(str(PACKAGED_SLIM_DB)) as c:
        probed = c.execute("SELECT filter_name FROM jinja_filter_probes "
                           "WHERE filter_name NOT IN ('length') LIMIT 1").fetchone()[0]
    typo = _errs(R12)
    assert _has(typo, "unknown_jinja_filter", "error", "lenght")
    probed_tpl = R12.replace("lenght", probed)
    assert not [e for e in _errs(probed_tpl) if e.code.value == "unknown_jinja_filter"]


def test_decision_on_unknown_type_stays_a_warning():
    # Row 13 keeps warning when the render type is not provably a non-bool.
    text = R13.replace("count: 0", 'count: "{{ vars.lookup_result }}"')
    items = _errs(text)
    assert not [e for e in items if e.severity == "error" and e.code.value == "non_boolean_condition"]


def test_undefined_name_far_from_any_defined_name_stays_a_warning():
    # Row 07 is a near-miss of `steps` (an error). An unrelated undefined name is not a typo.
    text = R07.replace("stepz", "zqxv")
    items = _errs(text)
    assert not [e for e in items if e.severity == "error" and "zqxv" in e.message]


# --- catalog cases: an in-test warmed box catalog, plus the same case on a generic one ---

def test_iso_literal_into_box_datetime_field_is_error(tmp_path):
    assert _has(_errs(R04, _box_catalog(tmp_path)), "bad_value", "error", "ISO")


def test_iso_literal_into_generic_datetime_field_is_warning(tmp_path):
    items = _errs(R04, _generic_catalog(tmp_path))
    assert not _has(items, "bad_value", "error", "ISO")


def test_epoch_ms_into_box_datetime_field_is_error(tmp_path):
    assert _has(_errs(R05, _box_catalog(tmp_path)), "bad_value", "error", "MILLISECONDS")


def test_unknown_record_field_is_error_on_box_catalog(tmp_path):
    from fsr_playbooks.mcp_server.tools_verify import (
        _db_override,
        _per_step_schema_checks,
    )
    coll, _ = parse_yaml(R10)
    with _db_override(str(_box_catalog(tmp_path))):
        issues = _per_step_schema_checks(coll)
    assert any(i["code"] == "unknown_record_field" and i["severity"] == "error" for i in issues), issues


def test_unknown_record_field_is_warning_on_generic_catalog(tmp_path):
    from fsr_playbooks.mcp_server.tools_verify import (
        _db_override,
        _per_step_schema_checks,
    )
    coll, _ = parse_yaml(R10)
    with _db_override(str(_generic_catalog(tmp_path))):
        issues = _per_step_schema_checks(coll)
    hits = [i for i in issues if i["code"] == "unknown_record_field"]
    assert hits and all(i["severity"] == "warning" for i in hits), hits


def test_missing_required_record_field_is_error_on_box_catalog(tmp_path):
    from fsr_playbooks.mcp_server.tools_verify import (
        _db_override,
        _per_step_schema_checks,
    )
    coll, _ = parse_yaml(R19)
    with _db_override(str(_box_catalog(tmp_path))):
        issues = _per_step_schema_checks(coll)
    assert any(i["code"] == "required_record_field_missing" and i["severity"] == "error" for i in issues), issues


def test_primitive_epoch_filter_on_box_datetime_field_is_error(tmp_path):
    assert _has(_errs(R16B, _box_catalog(tmp_path)), "bad_value", "error", "primitive")


def test_primitive_iso_filter_on_box_datetime_field_stays_clean(tmp_path):
    assert not [e for e in _errs(R16, _box_catalog(tmp_path)) if e.severity == "error"]


@needs_box
def test_picklist_value_missing_is_error_on_box_catalog():
    assert _has(_errs(R11, Path(_BOX_DB)), "bad_value", "error", "not in picklist")
