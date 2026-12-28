"""#222: push_playbook runs the verify gate before it writes.

Compile refuses only the errors it owns. Record fields, op params and graph
shape are verify-only, so a playbook verify flags used to reach the appliance.
These tests pin that the push refuses a blocking finding, passes a clean
playbook through to the write, and honours the `disable_checks` override.

No appliance is touched: the live config and client are stubbed, and the write
(`e2e.runner._push`) is replaced by a recorder. The refusal must happen before
any client is built.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

from fsr_playbooks import _catalog_meta
from fsr_playbooks.mcp_server.tools_execution import push_playbook
from fsr_playbooks.mcp_server.tools_verify import _db_override

_SLIM_DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"
_TOOLING = Path(__file__).resolve().parents[2] / "tooling"

# create_record on alerts with no `name`. alerts.name is required on a box.
_MISSING_REQUIRED = """\
collection: ZZ Push Verify Missing Required
description: create_record omits alerts.name (required).
visible: true
playbooks:
  - name: ZZ Push Verify Missing Required
    is_active: true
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
          description: "marker"
        step_variables: []
      - name: Done
        type: end
"""

_FIXED = _MISSING_REQUIRED.replace(
    '          description: "marker"',
    '          name: "marker"\n          description: "marker"')


def _box_catalog(tmp_path: Path) -> Path:
    """The packaged catalog with `alerts` rewritten to a box-like set (required
    `name`), stamped as read from an instance so unknown or missing fields are
    errors rather than warnings."""
    db = tmp_path / "box.db"
    shutil.copy(_SLIM_DB, db)
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM module_fields WHERE module_name = 'alerts'")
        c.executemany(
            "INSERT INTO module_fields (module_name, field_name, type, required) "
            "VALUES (?,?,?,?)",
            [("alerts", "name", "text", 1),
             ("alerts", "description", "text", 0)])
        _catalog_meta.ensure_table(c)
        _catalog_meta.record_modules_warmed(c)
    return db


class _Sentinel:
    """Stands in for the live client. Any use of it is a test failure only if
    the gate was supposed to refuse first; the refusal tests assert it is never
    built."""


@pytest.fixture
def stubs(monkeypatch):
    """Replace the live seams: pretend an appliance is configured, record the
    write instead of doing it, and make the 'live copy' a clean create."""
    if str(_TOOLING) not in sys.path:
        sys.path.insert(0, str(_TOOLING))
    import e2e.runner
    import probes._env

    class _Cfg:
        def is_live(self):
            return True

    state = {"built": 0, "pushed": 0}

    def _get_client():
        state["built"] += 1
        return _Sentinel()

    def _fake_push(client, coll, out_dir):
        state["pushed"] += 1

    monkeypatch.setattr(probes._env, "get_config", lambda: _Cfg())
    monkeypatch.setattr(probes._env, "get_client", _get_client)
    monkeypatch.setattr(e2e.runner, "_push", _fake_push)
    import fsr_playbooks.mcp_server.tools_execution as te
    monkeypatch.setattr(te, "_fetch_live_collection", lambda client, uuid: None)
    return state


def test_push_signature_takes_the_same_override_as_verify():
    import inspect
    params = inspect.signature(push_playbook).parameters
    assert "disable_checks" in params
    assert params["disable_checks"].default is None


def test_blocking_finding_refuses_the_push(tmp_path, stubs):
    with _db_override(str(_box_catalog(tmp_path))):
        res = push_playbook(_MISSING_REQUIRED)
    assert res["ok"] is False
    assert res["code"] == "verify_blocked"
    codes = {f["code"] for f in res["required_fixes"]}
    assert "required_record_field_missing" in codes
    assert "required_record_field_missing" in res["error"]
    assert stubs == {"built": 0, "pushed": 0}, "refusal must come before any client or write"


def test_clean_playbook_passes_the_gate_and_is_written(tmp_path, stubs):
    with _db_override(str(_box_catalog(tmp_path))):
        res = push_playbook(_FIXED)
    assert res["ok"] is True, res
    assert res["collection_name"] == "ZZ Push Verify Missing Required"
    assert stubs["pushed"] == 1


def test_disable_checks_group_lets_the_flagged_push_through(tmp_path, stubs):
    with _db_override(str(_box_catalog(tmp_path))):
        res = push_playbook(_MISSING_REQUIRED, disable_checks=["record"])
    assert res["ok"] is True, res
    assert stubs["pushed"] == 1


def test_disable_checks_code_lets_the_flagged_push_through(tmp_path, stubs):
    with _db_override(str(_box_catalog(tmp_path))):
        res = push_playbook(_MISSING_REQUIRED,
                            disable_checks=["required_record_field_missing"])
    assert res["ok"] is True, res
    assert stubs["pushed"] == 1


def test_unrelated_disable_checks_does_not_lift_the_refusal(tmp_path, stubs):
    with _db_override(str(_box_catalog(tmp_path))):
        res = push_playbook(_MISSING_REQUIRED, disable_checks=["jinja"])
    assert res["ok"] is False
    assert res["code"] == "verify_blocked"
    assert stubs["pushed"] == 0


def test_compile_refusal_still_comes_first(tmp_path, stubs):
    """A compile error keeps its own shape: the verify gate is not reached."""
    broken = _MISSING_REQUIRED.replace("type: end", "type: not_a_real_type")
    with _db_override(str(_box_catalog(tmp_path))):
        res = push_playbook(broken)
    assert res["ok"] is False
    assert res.get("code") != "verify_blocked"
    assert "errors" in res
