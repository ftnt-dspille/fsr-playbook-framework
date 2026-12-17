"""The catalog-not-warmed notice: one visible warning, never a blocker.

On the packaged slim catalog several checks need box data they do not have and
pass silently. compile_yaml adds one STALE_CATALOG warning per compile; verify
and the push gate carry it through. A box-warmed copy (stamped as read from an
instance) carries no notice.

No appliance is touched: the push gate's live seams are stubbed as in
test_push_runs_verify.py.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

from fsr_playbooks import _catalog_meta
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.catalog_warmth import (
    CATALOG_DEPENDENT_CHECKS,
    is_unwarmed_notice,
    unwarmed_catalog_finding,
)
from fsr_playbooks.compiler.errors import ErrorCode
from fsr_playbooks.ingestion_template import IngestionSpec, render_ingestion_yaml
from fsr_playbooks.mcp_server.tools_execution import push_playbook
from fsr_playbooks.mcp_server.tools_verify import _db_override, verify_playbook

_SLIM_DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"
_TOOLING = Path(__file__).resolve().parents[2] / "tooling"

_PLAYBOOK = render_ingestion_yaml(IngestionSpec(
    slug="acme-edr", label="Acme EDR",
    url="https://edr.example.com/api/v1/detections", records_path="items"))


def _warmed_copy(tmp_path: Path) -> Path:
    """The slim catalog stamped as read from a box (what `fsrpb warm` leaves)."""
    db = tmp_path / "warmed.db"
    shutil.copy(_SLIM_DB, db)
    with sqlite3.connect(db) as c:
        _catalog_meta.ensure_table(c)
        _catalog_meta.stamp_instance(c, instance_label="lab",
                                     base_url="https://box.example.com")
        _catalog_meta.record_modules_warmed(c)
        c.commit()
    return db


def _notices(warnings):
    return [w for w in warnings if is_unwarmed_notice(w)]


def test_slim_catalog_gets_one_warning_naming_the_skipped_checks():
    finding = unwarmed_catalog_finding(_SLIM_DB)
    assert finding is not None
    assert finding.code is ErrorCode.STALE_CATALOG
    assert finding.severity == "warning"
    for code, _ in CATALOG_DEPENDENT_CHECKS:
        assert code in finding.message
    assert f"{len(CATALOG_DEPENDENT_CHECKS)} checks" in finding.message
    assert "fsrpb warm" in (finding.suggestion or "")


def test_box_warmed_catalog_has_no_notice(tmp_path):
    assert unwarmed_catalog_finding(_warmed_copy(tmp_path)) is None


def test_missing_catalog_file_is_not_created(tmp_path):
    missing = tmp_path / "nope.db"
    assert unwarmed_catalog_finding(missing) is None
    assert not missing.exists()


def test_compile_adds_exactly_one_notice_not_one_per_step():
    res = compile_yaml(_PLAYBOOK, _SLIM_DB)
    assert res.ok, [str(e) for e in res.errors]
    assert len(res.ir.playbooks[0].steps) > 1
    assert len(_notices(res.errors)) == 1
    assert _notices(res.errors)[0].severity == "warning"


def test_compile_on_box_warmed_catalog_is_silent(tmp_path):
    res = compile_yaml(_PLAYBOOK, _warmed_copy(tmp_path))
    assert res.ok
    assert _notices(res.errors) == []


def test_notice_rides_along_with_a_blocked_compile():
    # A playbook with a real error stays blocked; the notice is an extra warning.
    broken = _PLAYBOOK.replace("next: Create Record", "next: Nowhere", 1)
    assert broken != _PLAYBOOK
    res = compile_yaml(broken, _SLIM_DB)
    assert not res.ok
    assert len(_notices(res.errors)) == 1


def test_verify_carries_the_notice_once_and_stays_ready(tmp_path):
    out = verify_playbook(_PLAYBOOK, db_path=str(_SLIM_DB))
    assert out["ready_to_push"] is True, out.get("required_fixes")
    notices = [w for w in out["warnings"] if w.get("code") == ErrorCode.STALE_CATALOG.value]
    assert len(notices) == 1
    assert notices[0]["severity"] == "warning"

    warmed = verify_playbook(_PLAYBOOK, db_path=str(_warmed_copy(tmp_path)))
    assert not [w for w in warmed["warnings"] if w.get("code") == "stale_catalog"]


# One playbook, one create_record on alerts. The push gate reads the first
# playbook's name, so a multi-playbook collection is not the case under test.
_SINGLE = """\
collection: ZZ Catalog Notice Push
description: one create_record, no box data needed.
visible: true
playbooks:
  - name: ZZ Catalog Notice Push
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
          name: "marker"
          description: "marker"
        step_variables: []
      - name: Done
        type: end
"""


def test_push_gate_reports_the_notice_on_the_slim_catalog(monkeypatch):
    if str(_TOOLING) not in sys.path:
        sys.path.insert(0, str(_TOOLING))
    import e2e.runner
    import probes._env

    class _Cfg:
        def is_live(self):
            return True

    pushed = {"n": 0}
    monkeypatch.setattr(probes._env, "get_config", lambda: _Cfg())
    monkeypatch.setattr(probes._env, "get_client", lambda: object())
    monkeypatch.setattr(e2e.runner, "_push", lambda *a, **k: pushed.__setitem__("n", pushed["n"] + 1))
    import fsr_playbooks.mcp_server.tools_execution as te
    monkeypatch.setattr(te, "_fetch_live_collection", lambda client, uuid: None)

    with _db_override(str(_SLIM_DB)):
        res = push_playbook(_SINGLE)
    assert res["ok"] is True, res
    assert pushed["n"] == 1
    notices = [w for w in res["warnings"] if w["code"] == "stale_catalog"]
    assert len(notices) == 1
