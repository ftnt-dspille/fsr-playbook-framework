"""Offline half of the slip-probe corpus (fsr_playbooks/probes/slips/).

Every case file is a playbook that FortiSOAR accepts and that fails or misbehaves at run time
when a box runs it (the live half is ``fsrpb slip-probe --instance <name>``). This test
reads the same files and checks what fsrpb says offline:

  * a slip with a fsrpb.code and severity error/warning must be CAUGHT;
  * a slip with severity none is an open gap and must stay SLIPS (the test fails when a
    check lands, so the metadata is flipped to the new code in the same change);
  * a control must compile clean.

Cases with ``catalog: box`` need a box-warmed catalog. A synthetic one (the packaged DB with
the ``alerts`` module replaced by a small, stamped set) stands in here; the live runner uses
the real box catalog.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.probes import (
    Case,
    FsrpbExpect,
    LiveExpect,
    Readback,
    case_text,
    finding_matches,
    fsrpb_items,
    fsrpb_state,
    live_state,
    load_cases,
    observe,
    verdict,
)

_SLIM_DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"
CASES = {c.id: c for c in load_cases()}


def _text(pid: str) -> str:
    return case_text(CASES[pid])


def _box_catalog(tmp_path: Path) -> Path:
    """The packaged DB with `alerts` replaced by a small set (a required `name`, a datetime
    `eventTime`, a picklist, a text `description`), stamped as read from an instance so an
    unknown field is an error."""
    import shutil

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
            ("alerts", "severity", "picklist", 0),
        ])
        c.execute("UPDATE module_fields SET picklist_name = 'Severity' "
                  "WHERE module_name = 'alerts' AND field_name = 'severity'")
        c.execute("DELETE FROM picklists WHERE list_name = 'Severity'")
        c.executemany("INSERT INTO picklists (list_name, item_value, item_iri) VALUES (?,?,?)", [
            ("Severity", v, f"/api/3/picklists/sev-{i}") for i, v in enumerate(
                ["Critical", "High", "Low", "Medium", "Minimal"])])
        _catalog_meta.ensure_table(c)
        _catalog_meta.record_modules_warmed(c)
    return db


def _generic_catalog(tmp_path: Path) -> Path:
    db = _box_catalog(tmp_path)
    with sqlite3.connect(db) as c:
        c.execute("DELETE FROM _catalog_meta WHERE key IN ('modules_warmed_at', 'base_url_hash')")
    return db


def _db_for(case: Case, tmp_path: Path) -> Path:
    return _SLIM_DB if case.fsrpb.catalog == "packaged" else _box_catalog(tmp_path)


def _items(pid: str, tmp_path: Path) -> list[tuple[str, str, str]]:
    case = CASES[pid]
    return fsrpb_items(_text(pid), _db_for(case, tmp_path))


def _has(items, code, severity, needle):
    return any(c == code and s == severity and needle in m for c, s, m in items)


# --- the corpus as a whole -------------------------------------------------------------------

def test_corpus_loads_with_unique_ids():
    assert len(CASES) >= 29
    assert len(CASES) == len(load_cases())


def test_every_case_matches_its_offline_metadata(tmp_path):
    bad = []
    for pid, case in CASES.items():
        items = _items(pid, tmp_path)
        state = fsrpb_state(case, items)
        if case.kind == "control":
            want = "CLEAN"
        elif case.fsrpb.severity == "none":
            want = "SLIPS"
        else:
            want = "CAUGHT"
        if state != want:
            bad.append((pid, state, want))
        if want == "CAUGHT" and not finding_matches(case, items):
            bad.append((pid, "code/needle", case.fsrpb.code, case.fsrpb.needle))
    assert not bad, bad


@pytest.mark.parametrize("pid", sorted(c.id for c in CASES.values() if c.kind == "control"))
def test_control_compiles_clean(pid, tmp_path):
    assert not [i for i in _items(pid, tmp_path) if i[1] == "error"]


# --- the targeted assertions the corpus was written for ---------------------------------------

def test_default_null_length_stays_a_warning_with_the_live_message(tmp_path):
    items = _items("02", tmp_path)
    assert _has(items, "bad_value", "warning", "default")
    assert not _has(items, "bad_value", "error", "default")
    msg = next(m for c, s, m in items if "default" in m)
    assert "has no len()" in msg and "NoneType" in msg
    from fsr_playbooks.compiler import compile_yaml
    res = compile_yaml(_text("02"), _SLIM_DB)
    assert "default('', true)" in next(e.suggestion for e in res.errors if "default" in e.message)


def test_unknown_filter_spelling_is_error_and_probed_filter_is_not(tmp_path):
    from fsr_playbooks._db import PACKAGED_SLIM_DB
    with sqlite3.connect(str(PACKAGED_SLIM_DB)) as c:
        probed = c.execute("SELECT filter_name FROM jinja_filter_probes "
                           "WHERE filter_name NOT IN ('length') LIMIT 1").fetchone()[0]
    assert _has(_items("12", tmp_path), "unknown_jinja_filter", "error", "lenght")
    probed_tpl = _text("12").replace("lenght", probed)
    assert not [c for c, s, m in fsrpb_items(probed_tpl, _SLIM_DB) if c == "unknown_jinja_filter"]


def test_decision_on_unknown_type_stays_a_warning():
    text = _text("13").replace("count: 0", 'count: "{{ vars.lookup_result }}"')
    items = fsrpb_items(text, _SLIM_DB)
    assert not [i for i in items if i[1] == "error" and i[0] == "non_boolean_condition"]


def test_undefined_name_far_from_any_defined_name_stays_a_warning():
    text = _text("07").replace("stepz", "zqxv")
    items = fsrpb_items(text, _SLIM_DB)
    assert not [i for i in items if i[1] == "error" and "zqxv" in i[2]]


def test_unknown_record_field_is_error_on_box_catalog(tmp_path):
    from fsr_playbooks.mcp_server.tools_verify import (
        _db_override,
        _per_step_schema_checks,
    )
    coll, _ = parse_yaml(_text("10"))
    with _db_override(str(_box_catalog(tmp_path))):
        issues = _per_step_schema_checks(coll)
    assert any(i["code"] == "unknown_record_field" and i["severity"] == "error" for i in issues), issues


def test_unknown_record_field_is_warning_on_generic_catalog(tmp_path):
    from fsr_playbooks.mcp_server.tools_verify import (
        _db_override,
        _per_step_schema_checks,
    )
    coll, _ = parse_yaml(_text("10"))
    with _db_override(str(_generic_catalog(tmp_path))):
        issues = _per_step_schema_checks(coll)
    hits = [i for i in issues if i["code"] == "unknown_record_field"]
    assert hits and all(i["severity"] == "warning" for i in hits), hits


def test_missing_required_record_field_is_error_on_box_catalog(tmp_path):
    from fsr_playbooks.mcp_server.tools_verify import (
        _db_override,
        _per_step_schema_checks,
    )
    coll, _ = parse_yaml(_text("19"))
    with _db_override(str(_box_catalog(tmp_path))):
        issues = _per_step_schema_checks(coll)
    assert any(i["code"] == "required_record_field_missing" and i["severity"] == "error" for i in issues), issues


def test_iso_literal_into_box_datetime_field_is_error(tmp_path):
    assert _has(_items("04", tmp_path), "bad_value", "error", "ISO")


def test_iso_literal_into_generic_datetime_field_is_warning(tmp_path):
    items = fsrpb_items(_text("04"), _generic_catalog(tmp_path))
    assert not _has(items, "bad_value", "error", "ISO")


def test_epoch_ms_into_box_datetime_field_is_error(tmp_path):
    assert _has(_items("05", tmp_path), "bad_value", "error", "MILLISECONDS")


def test_primitive_epoch_filter_on_box_datetime_field_is_error(tmp_path):
    assert _has(_items("16b", tmp_path), "bad_value", "error", "primitive")


# --- the verdict logic the live runner shares with this file ---------------------------------

def _case(kind="slip", *, sev="error", code="bad_value", outcome="fails", error="boom", rb=None):
    fs = FsrpbExpect(code=code, severity=sev, needle=None, catalog="packaged")
    lv = LiveExpect(outcome=outcome, error=error, readback=rb)
    return Case(id="x", title="t", kind=kind, bug_class="c", fsrpb=fs, live=lv,
                proven_on="8.0.1", notes="", path=Path("x.yaml"), doc={})


def test_fsrpb_state_error_needs_an_error_not_a_warning():
    c = _case(sev="error", code="bad_value")
    assert fsrpb_state(c, [("bad_value", "error", "m")]) == "CAUGHT"
    assert fsrpb_state(c, [("bad_value", "warning", "m")]) == "SLIPS"
    assert fsrpb_state(c, []) == "SLIPS"


def test_fsrpb_state_open_gap_flips_to_caught_when_a_check_lands():
    c = _case(sev="none", code=None)
    assert fsrpb_state(c, []) == "SLIPS"


def test_control_is_clean_only_without_error_findings():
    ctl = _case(kind="control", sev="none", code=None, outcome="passes", error=None)
    assert fsrpb_state(ctl, []) == "CLEAN"
    assert fsrpb_state(ctl, [("x", "error", "m")]) == "BLOCKED"
    assert verdict(ctl, fsrpb="CLEAN", live=live_state(ctl, observed="passes")) == "CONTROL OK"
    assert verdict(ctl, fsrpb="BLOCKED", live="PASSES LIVE") == "CONTROL BROKEN"
    assert verdict(ctl, fsrpb="CLEAN", live="FAILS LIVE") == "CONTROL BROKEN"


def test_live_state_fails_matches_error_text():
    c = _case(outcome="fails", error="built-in method")
    assert live_state(c, observed="fails", error_text="x built-in method items") == "STILL FAILS LIVE"
    assert live_state(c, observed="fails", error_text="other") == "FAILS DIFFERENTLY"
    assert live_state(c, observed="passes") == "NO LONGER FAILS (FSR changed)"


def test_observe_silent_readback_value_and_absent_record():
    rb = Readback(record="r", field="description", expect="built-in method")
    c = _case(outcome="silent", error=None, rb=rb)
    assert observe(c, run_status="finished", readback_found=True,
                   readback_value="values: <built-in method values>") == "silent"
    assert observe(c, run_status="finished", readback_found=True, readback_value="ok") == "passes"
    assert observe(c, run_status="failed") == "fails"
    absent = Readback(record="r", field="description", expect=None)
    c2 = _case(outcome="silent", error=None, rb=absent)
    assert observe(c2, run_status="finished", readback_found=False) == "silent"
    assert live_state(c2, observed="silent") == "STILL FAILS LIVE"


def test_unobserved_slip_reports_not_observable_unless_it_fails():
    c = _case(outcome="unobserved", error=None)
    assert live_state(c, observed="passes") == "NOT OBSERVABLE"
    assert live_state(c, observed="fails") == "FAILS DIFFERENTLY"


def test_correct_readback_is_bug_live_when_the_value_is_missing():
    rb = Readback(record="r", field="description", expect="readback=[hello]", correct=True)
    c = _case(outcome="silent", error=None, rb=rb)
    assert observe(c, run_status="finished", readback_found=True,
                   readback_value="readback=[hello]") == "passes"
    assert observe(c, run_status="finished", readback_found=True,
                   readback_value="readback=[]") == "silent"
    assert observe(c, run_status="finished", readback_found=False) == "silent"


def test_fsrpb_state_refused_push_counts_as_caught():
    c = _case(sev="error", code="bad_value")
    assert fsrpb_state(c, [], push_refused=True) == "CAUGHT"


def test_every_silent_slip_has_a_readback_or_a_companion():
    for c in CASES.values():
        if c.kind == "slip" and c.live.outcome == "silent":
            assert c.live.readback is not None or c.live.via is not None, c.id
        if c.live.via is not None:
            assert c.live.via in CASES and CASES[c.live.via].live.readback is not None, c.id


def test_no_slip_is_judged_not_observable_when_it_has_a_readback():
    for c in CASES.values():
        if c.kind == "slip" and (c.live.readback is not None or c.live.via is not None):
            assert c.live.outcome != "unobserved", c.id
