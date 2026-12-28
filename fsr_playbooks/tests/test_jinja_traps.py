"""Jinja runtime traps the linter catches before a run (compiler/jinja_traps.py).

Each case pairs the failing form seen live with the fixed form, which must lint clean.
"""
from __future__ import annotations

import pytest

from fsr_playbooks.compiler.jinja_render import find_undefined_bare_names
from fsr_playbooks.compiler.linter import lint
from fsr_playbooks.compiler.parser import parse_yaml

_HEAD = """collection: Traps
playbooks:
  - name: Traps
    steps:
      - name: start
        type: start
        resources: [alerts]
        next: Get
      - name: Get
        type: code_snippet
        code: |
          print({"a": 1})
        next: Find
      - name: Find
        type: find_record
        module: alerts
        query:
          logic: AND
          filters: []
        next: Make
      - name: Make
        type: create_record
        module: indicators
        fields:
          value: "1.2.3.4"
        next: Use
"""


def _lint(use_step: str) -> list[str]:
    text = _HEAD + use_step
    coll, errs = parse_yaml(text)
    assert coll is not None, errs
    return [f"{e.severity}: {e.message}" for e in lint(text, coll)]


def _set_var(expr: str) -> str:
    return ("      - name: Use\n        type: set_variable\n        vars:\n"
            f"          x: \"{expr}\"\n")


def _hits(findings: list[str], needle: str) -> list[str]:
    return [f for f in findings if needle in f]


# --- dict-method collision (lab-task #190: the generic-http Digest sample) -------------

@pytest.mark.parametrize("expr", [
    "{% for k, v in vars.steps.Get.data.code_output.items %}{{ k }}{% endfor %}",
    "{{ vars.steps.Get.data.code_output.values | list }}",
    "{{ vars.steps.Get.data.code_output.keys | length }}",
])
def test_dict_method_attribute_warns(expr):
    # A warning: compile rewrites the uncalled name to the key (dict_method_refs).
    hits = _hits(_lint(_set_var(expr)), "dict METHOD")
    assert hits and hits[0].startswith("warning"), hits


@pytest.mark.parametrize("expr", [
    "{% for k, v in vars.steps.Get.data.code_output.items() %}{{ k }}{% endfor %}",
    "{{ vars.steps.Get.data.code_output['items'] }}",
    "{{ vars.steps.Get.data.count }}",          # a plain key on a dict, not a method
    "{{ loop_free | default(1) }}",
])
def test_dict_method_clean_forms(expr):
    assert not _hits(_lint(_set_var(expr)), "dict METHOD")


def test_vars_runtime_key_is_not_a_dict_method():
    # `vars.items` is the engine's reserved for_each key, not dict.items().
    assert not _hits(_lint(_set_var("{{ vars.items | length }}")), "dict METHOD")


# --- default() does not catch None ----------------------------------------------------

def test_default_without_boolean_before_length_warns():
    hits = _hits(_lint(_set_var("{{ vars.input.records[0].tags | default([]) | length }}")),
                 "default()")
    assert hits and hits[0].startswith("warning")


@pytest.mark.parametrize("expr", [
    "{{ vars.input.records[0].tags | default([], true) | length }}",
    "{{ vars.input.records[0].count | default(0) | int }}",   # int turns None into 0
    "{{ vars.input.records[0].name | default('') | lower }}",  # stringifies, does not fail
])
def test_default_none_clean_forms(expr):
    assert not _hits(_lint(_set_var(expr)), "default()")


# --- whole step output inlined into a code snippet -----------------------------------

def test_snippet_inlining_a_find_record_result_warns():
    step = ("      - name: Use\n        type: code_snippet\n        code: |\n"
            "          rows = {{ vars.steps.Find }}\n          print(len(rows))\n")
    assert _hits(_lint(step), "inlines the whole output")


def test_snippet_inlining_selected_fields_is_clean():
    step = ("      - name: Use\n        type: code_snippet\n        code: |\n"
            "          names = {{ vars.steps.Find | map(attribute='name') | list | tojson }}\n"
            "          small = {{ vars.steps.Get }}\n"
            "          print(len(names))\n")
    assert not _hits(_lint(step), "inlines the whole output")


# --- date fields are epoch seconds ---------------------------------------------------

def _update(value: str) -> str:
    return ("      - name: Use\n        type: update_record\n        module: alerts\n"
            "        record: \"{{ vars.input.records[0]['@id'] }}\"\n        fields:\n"
            f"          eventTime: \"{value}\"\n")


def test_iso_date_write_warns():
    assert _hits(_lint(_update("{{ arrow.utcnow().isoformat() }}")), "ISO date")


def test_epoch_ms_write_warns():
    assert _hits(_lint(_update("{{ (arrow.utcnow().int_timestamp * 1000) | int }}")), "MILLISECONDS")


def test_epoch_seconds_write_is_clean():
    f = _lint(_update("{{ arrow.utcnow().int_timestamp }}"))
    assert not _hits(f, "ISO date") and not _hits(f, "MILLISECONDS")


# --- tuple loop targets are defined names (was a false 'undefined' warning) ------------

@pytest.mark.parametrize("tpl", [
    "{% for k, v in vars.x.items() %}{{ k }}={{ v }}{% endfor %}",
    "{% set a, b = vars.pair %}{{ a }}{{ b }}",
    "{% with z = 1 %}{{ z }}{% endwith %}",
])
def test_unpacked_targets_are_not_undefined(tpl):
    assert find_undefined_bare_names(tpl) == []


def test_a_real_undefined_name_still_reported():
    assert [n for n, _ in find_undefined_bare_names("{{ nope }}")] == ["nope"]


# --- date writes judged against the module catalog ------------------------------------

def _catalog_db(tmp_path, *, box: bool):
    import sqlite3

    from fsr_playbooks import _catalog_meta
    db = tmp_path / "ref.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE module_fields (module_name TEXT, field_name TEXT, type TEXT)")
        c.executemany("INSERT INTO module_fields VALUES ('alerts', ?, ?)",
                      [("eventTime", "datetime"), ("description", "text")])
        _catalog_meta.ensure_table(c)
        if box:
            _catalog_meta.record_modules_warmed(c)
    return db


def _lint_db(use_step: str, db) -> list[str]:
    text = _HEAD + use_step
    coll, errs = parse_yaml(text)
    assert coll is not None, errs
    return [f"{e.severity}: {e.message}" for e in lint(text, coll, db_path=db)]


def _update_field(field: str, value: str) -> str:
    return _update(value).replace("eventTime:", f"{field}:")


def test_iso_into_box_datetime_field_is_error(tmp_path):
    hits = _hits(_lint_db(_update("{{ arrow.utcnow().isoformat() }}"), _catalog_db(tmp_path, box=True)), "ISO date")
    assert hits and hits[0].startswith("error")


def test_iso_into_generic_catalog_datetime_field_warns(tmp_path):
    hits = _hits(_lint_db(_update("{{ arrow.utcnow().isoformat() }}"), _catalog_db(tmp_path, box=False)), "ISO date")
    assert hits and hits[0].startswith("warning")


def test_iso_into_text_field_is_fine(tmp_path):
    out = _lint_db(_update_field("description", "Seen {{ arrow.utcnow().isoformat() }}"), _catalog_db(tmp_path, box=True))
    assert not _hits(out, "ISO date")


def test_epoch_ms_into_box_datetime_field_is_error(tmp_path):
    hits = _hits(_lint_db(_update("{{ arrow.utcnow().timestamp() * 1000 }}"), _catalog_db(tmp_path, box=True)), "MILLISECONDS")
    assert hits and hits[0].startswith("error")
