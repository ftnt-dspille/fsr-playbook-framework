"""A find_record filter on a picklist field compares the item's IRI, not its label.

Live on FortiSOAR 8.0.1 (probe H08): `severity` = "High" found 0 alerts, the same filter
with the item's IRI found records. With a box catalog the label becomes the IRI (one warning per
rewrite); without the box's catalog nothing can be substituted, so the label is reported.
"""
from __future__ import annotations

import sqlite3

import pytest

from fsr_playbooks.compiler.find_picklist_labels import normalize_find_picklist_labels
from fsr_playbooks.compiler.parser import parse_yaml

IRI = "/api/3/picklists/40187287-89fc-4e9c-b717-e9443d57eedb"

_DDL = """
CREATE TABLE _catalog_meta (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT NOT NULL);
CREATE TABLE module_fields (module_name TEXT NOT NULL, field_name TEXT NOT NULL, title TEXT,
    type TEXT, required INTEGER DEFAULT 0, picklist_options TEXT, tooltip TEXT, picklist_name TEXT,
    PRIMARY KEY (module_name, field_name));
CREATE TABLE picklists (list_name TEXT NOT NULL, item_value TEXT NOT NULL, item_iri TEXT NOT NULL,
    PRIMARY KEY (list_name, item_value));
"""


def _catalog(tmp_path, *, instance: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "cat.db")
    conn.executescript(_DDL)
    if instance:
        conn.execute("INSERT INTO _catalog_meta VALUES ('base_url_hash', 'abc', '2026-12-16')")
    conn.executemany("INSERT INTO module_fields VALUES (?,?,?,?,?,?,?,?)", [
        ("alerts", "severity", "Severity", "picklist", 0, None, None, "Severity"),
        ("alerts", "name", "Name", "text", 0, None, None, None),
    ])
    conn.executemany("INSERT INTO picklists VALUES (?,?,?)", [
        ("Severity", "High", IRI),
        ("Severity", "Low", "/api/3/picklists/11111111-0000-0000-0000-000000000000"),
        ("Other", "High", "/api/3/picklists/22222222-0000-0000-0000-000000000000"),
    ])
    conn.commit()
    return conn


def _pb(filters: str, module: str = "alerts") -> str:
    return f"""collection: C
playbooks:
  - name: P
    steps:
      - {{name: Start, type: start, next: Find}}
      - name: Find
        type: find_record
        module: {module}
        filters:
{filters}
        next: Done
      - {{name: Done, type: end}}
"""


def _run(tmp_path, text: str, *, instance: bool = True):
    conn = _catalog(tmp_path, instance=instance)
    coll, errs = parse_yaml(text)
    assert coll is not None, errs
    fixes = normalize_find_picklist_labels(coll, conn)
    conn.close()
    return coll.playbooks[0].steps[1].arguments["filters"], fixes


def _sev(value: str) -> str:
    return f"""          - type: primitive
            field: severity
            value: {value}
            operator: eq"""


def test_label_is_rewritten_to_iri_with_box_catalog(tmp_path):
    filters, fixes = _run(tmp_path, _pb(_sev("High")))
    assert filters[0]["value"] == IRI
    assert len(fixes) == 1 and fixes[0].severity == "warning"
    assert "label 'High'" in fixes[0].message and IRI in fixes[0].message


def test_iri_value_is_untouched_and_silent(tmp_path):
    filters, fixes = _run(tmp_path, _pb(_sev(IRI)))
    assert filters[0]["value"] == IRI
    assert fixes == []


def test_list_value_rewrites_each_label(tmp_path):
    text = _pb("""          - type: primitive
            field: severity
            value: [High, Low]
            operator: in""")
    filters, fixes = _run(tmp_path, text)
    assert filters[0]["value"][0] == IRI
    assert filters[0]["value"][1] == "/api/3/picklists/11111111-0000-0000-0000-000000000000"
    assert len(fixes) == 2


def test_label_without_box_catalog_is_warned_not_rewritten(tmp_path):
    filters, fixes = _run(tmp_path, _pb(_sev("High")), instance=False)
    assert filters[0]["value"] == "High"
    assert len(fixes) == 1 and fixes[0].severity == "warning"
    assert "not substituted" in fixes[0].message


def test_non_picklist_field_is_untouched(tmp_path):
    text = _pb("""          - type: primitive
            field: name
            value: High
            operator: eq""")
    filters, fixes = _run(tmp_path, text)
    assert filters[0]["value"] == "High" and fixes == []


def test_same_label_on_another_list_is_not_used(tmp_path):
    # "High" is an item of Other too; only the field's own list (Severity) counts.
    filters, _ = _run(tmp_path, _pb(_sev("High")))
    assert filters[0]["value"] == IRI


def test_unknown_label_is_left_for_the_validator(tmp_path):
    filters, fixes = _run(tmp_path, _pb(_sev("Nonsense")))
    assert filters[0]["value"] == "Nonsense" and fixes == []


def test_relationship_field_is_skipped(tmp_path):
    text = _pb("""          - type: primitive
            field: assignedTo.severity
            value: High
            operator: eq""")
    filters, fixes = _run(tmp_path, text)
    assert filters[0]["value"] == "High" and fixes == []


def test_nested_group_is_walked(tmp_path):
    text = _pb("""          - logic: OR
            filters:
              - type: primitive
                field: severity
                value: High
                operator: eq""")
    filters, fixes = _run(tmp_path, text)
    assert filters[0]["filters"][0]["value"] == IRI
    assert len(fixes) == 1


@pytest.mark.parametrize("step_type", ["set_variable", "create_record"])
def test_only_find_record_steps_are_touched(tmp_path, step_type):
    text = f"""collection: C
playbooks:
  - name: P
    steps:
      - {{name: Start, type: start, next: S}}
      - name: S
        type: {step_type}
        module: alerts
        filters:
{_sev("High")}
        next: Done
      - {{name: Done, type: end}}
"""
    filters, fixes = _run(tmp_path, text)
    assert filters[0]["value"] == "High" and fixes == []
