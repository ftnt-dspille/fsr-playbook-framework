"""The picklist-name check reads the list name from both Jinja forms."""

import sqlite3

from fsr_playbooks.compiler.linter import _check_picklist_names


def _catalog(tmp_path):
    db = tmp_path / "catalog.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE picklists (list_name, item_value)")
    conn.executemany("INSERT INTO picklists VALUES (?, ?)",
                     [("Severity", "High"), ("Severity", "Low"), ("AlertStatus", "Open")])
    conn.commit()
    conn.close()
    return db


def test_piped_form_value_is_not_read_as_a_list_name(tmp_path):
    text = 'severity: "{{ \'Severity\' | picklist(\'High\', \'@id\') }}"'
    assert _check_picklist_names(text, _catalog(tmp_path)) == []


def test_call_form_still_checks_the_list_name(tmp_path):
    text = "status: \"{{ picklist('Status', 'Open') }}\""
    errs = _check_picklist_names(text, _catalog(tmp_path))
    assert [e.path for e in errs] == ["picklist('Status')"]


def test_piped_form_wrong_list_name_still_flagged(tmp_path):
    text = "status: \"{{ 'Status' | picklist('Open', '@id') }}\""
    errs = _check_picklist_names(text, _catalog(tmp_path))
    assert [e.path for e in errs] == ["picklist('Status')"]
