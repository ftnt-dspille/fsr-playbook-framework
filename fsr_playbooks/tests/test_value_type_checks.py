"""Value-type checks that predict a run-time failure the text already proves.

Covers the three live slips handled in the jinja_traps module: a for_each over a non-list
literal (probes H01-H03), `| int` on non-numeric text (H07), and a connector result key typo
(17r). The repro playbooks are the proven-slip probe cases with their probe block removed,
so the compiler sees the text the box received.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from fsr_playbooks.compiler.grounded_shapes import GroundedShapeStore
from fsr_playbooks.compiler.jinja_traps import check_collection
from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.compiler.pipeline import compile_yaml

_SLIM_DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"
_FIX = Path(__file__).resolve().parent / "fixtures" / "slips"

_HEAD = (
    "collection: VT Probe\n"
    "playbooks:\n"
    "- name: VT Probe\n"
    "  is_active: true\n"
    "  steps:\n"
    "  - name: trigger\n"
    "    type: start\n"
    "    next: Make\n"
)


def _for_each_pb(*writers: str, item: str = "{{ vars.items_in }}") -> str:
    """A playbook whose set_variable steps write `items_in` (one per writer line) and a
    create_record loop over `item`."""
    sets = ""
    nxt = "Per"
    for i, w in enumerate(writers):
        name = "Make" if i == 0 else f"Set {i}"
        sets += (f"  - name: {name}\n    type: set_variable\n    next: {nxt}\n"
                 f"    vars:\n      items_in: {w}\n")
        nxt = f"Set {i + 1}" if i + 1 < len(writers) else "Per"
    # the first set_variable is named Make, so the trigger's `next` is correct for one writer
    text = _HEAD + sets.replace("  - name: Make", "  - name: Make", 1)
    text = text.replace("    next: Make\n", "    next: " + ("Make" if writers else "Per") + "\n", 1)
    text += (
        "  - name: Per\n"
        "    type: create_record\n"
        "    next: Done\n"
        "    module: alerts\n"
        "    operation: Replace\n"
        "    for_each:\n"
        f"      item: '{item}'\n"
        "      parallel: false\n"
        "      condition: ''\n"
        "    fields:\n"
        "      name: x {{ vars.item }}\n"
        "    step_variables: []\n"
        "  - name: Done\n"
        "    type: end\n"
    )
    return text


def _codes(text: str, db: Path = _SLIM_DB) -> list[tuple[str, str]]:
    r = compile_yaml(text, db)
    return [(e.code.value, e.severity) for e in r.errors
            if e.code.value == "bad_value" and "for_each" in e.message]


def _numeric_pb(value_yaml: str) -> str:
    return (
        _HEAD.replace("    next: Make\n", "    next: W\n")
        + "  - name: W\n"
        "    type: create_record\n"
        "    next: Done\n"
        "    module: alerts\n"
        "    operation: Replace\n"
        "    fields:\n"
        "      name: x\n"
        f"      description: \"n=[{{{{ {value_yaml} | int }}}}]\"\n"
        "    step_variables: []\n"
        "  - name: Done\n"
        "    type: end\n"
    )


def _int_on_var_pb(value_yaml: str) -> str:
    return (
        _HEAD
        + "  - name: Make\n    type: set_variable\n    next: W\n    vars:\n"
        f"      s: {value_yaml}\n"
        "  - name: W\n    type: create_record\n    next: Done\n    module: alerts\n"
        "    operation: Replace\n    fields:\n      name: x\n"
        "      description: 'n=[{{ vars.s | int }}]'\n    step_variables: []\n"
        "  - name: Done\n    type: end\n"
    )


# --- #255: for_each over a literal that is not a list ------------------------------------

@pytest.mark.parametrize("value", ["alpha,beta", "null", "3", "true", "1.5"])
def test_for_each_over_non_list_literal_is_an_error(value):
    assert ("bad_value", "error") in _codes(_for_each_pb(value))


def test_repro_probes_h01_h02_h03_are_errors_on_the_slim_db():
    for name in ("h01_for_each_string", "h02_for_each_null", "h03_for_each_int"):
        codes = _codes((_FIX / f"{name}.yaml").read_text())
        assert ("bad_value", "error") in codes, name


def test_for_each_over_a_list_literal_is_clean():
    assert _codes(_for_each_pb("[alpha, beta]")) == []


def test_for_each_over_a_json_list_string_is_clean():
    assert _codes(_for_each_pb("'[\"a\", \"b\"]'")) == []


def test_for_each_over_a_dynamic_value_is_not_claimed():
    text = _for_each_pb("'{{ vars.input.params.x }}'")
    assert _codes(text) == []


def test_for_each_with_a_list_writer_too_is_not_claimed():
    # Two writers, one a list: the type varies, so no rule may claim the loop fails.
    assert _codes(_for_each_pb("alpha", "[x, y]")) == []


# --- #258: | int / | float on non-numeric text ------------------------------------------

def test_int_on_non_numeric_literal_is_an_error():
    assert ("bad_value", "error") in _codes_int(_numeric_pb("'abc'"))


def _codes_int(text: str) -> list[tuple[str, str]]:
    r = compile_yaml(text, _SLIM_DB)
    return [(e.code.value, e.severity) for e in r.errors if "| int" in e.message]


def test_repro_probe_h07_is_an_error_on_the_slim_db():
    assert ("bad_value", "error") in _codes_int((_FIX / "h07_jinja_int_nonnumeric.yaml").read_text())


def test_int_on_numeric_text_is_clean():
    assert _codes_int(_int_on_var_pb("'42'")) == []


def test_int_on_a_variable_set_by_an_expression_is_not_claimed():
    assert _codes_int(_int_on_var_pb("'{{ vars.input.params.n }}'")) == []


def test_int_on_a_variable_set_to_non_numeric_text_is_an_error():
    assert ("bad_value", "error") in _codes_int(_int_on_var_pb("abc"))


# --- #257: connector result key typo (grounded measured output) --------------------------

_OBSERVED = {"data": {"root": {"item": "1"}}, "status": "Success", "message": "", "operation": None}


def _parse(text: str):
    coll, errs = parse_yaml(text)
    assert coll is not None, errs
    return coll


def _db_with_store(tmp_path: Path, observed: dict | None) -> sqlite3.Connection:
    """An empty DB file; when `observed` is given, a grounded store beside it holds that
    measured output for cyops_utilities:xml_to_dictionary."""
    conn = sqlite3.connect(tmp_path / "ref.db")
    if observed is not None:
        store = GroundedShapeStore.load(tmp_path / "grounded_shapes.json")
        store.observe("cyops_utilities", "xml_to_dictionary", observed)
        store.save(tmp_path / "grounded_shapes.json")
    return conn


def _result_text(key: str) -> str:
    return (_FIX / "17r_result_key_absent_readback.yaml").read_text().replace(
        "data.root.itme", f"data.root.{key}")


def _did_you_mean(errs) -> list:
    return [e for e in errs if "did you mean" in e.message]


def test_result_key_typo_warns_with_did_you_mean(tmp_path):
    conn = _db_with_store(tmp_path, _OBSERVED)
    typo = _did_you_mean(check_collection(_parse(_result_text("itme")), conn))
    assert len(typo) == 1
    assert typo[0].severity == "warning"
    assert "'item'" in typo[0].message


def test_correct_result_key_is_clean(tmp_path):
    conn = _db_with_store(tmp_path, _OBSERVED)
    assert _did_you_mean(check_collection(_parse(_result_text("item")), conn)) == []


def test_no_grounded_store_means_no_result_key_finding(tmp_path):
    conn = _db_with_store(tmp_path, None)
    assert _did_you_mean(check_collection(_parse(_result_text("itme")), conn)) == []


def test_result_key_far_from_any_measured_key_is_not_guessed(tmp_path):
    conn = _db_with_store(tmp_path, _OBSERVED)
    assert _did_you_mean(check_collection(_parse(_result_text("zzqqxx")), conn)) == []


# --- #230: unknown filter is an error (proven-slips row 12, already in place) -------------

def test_unknown_filter_is_an_error_on_the_slim_db():
    text = (
        _HEAD.replace("    next: Make\n", "    next: W\n")
        + "  - name: W\n    type: set_variable\n    next: Done\n    vars:\n"
        "      n: \"{{ 'abcd' | lenght }}\"\n"
        "  - name: Done\n    type: end\n"
    )
    hits = [e for e in compile_yaml(text, _SLIM_DB).errors if e.code.value == "unknown_jinja_filter"]
    assert hits and all(e.severity == "error" for e in hits)
