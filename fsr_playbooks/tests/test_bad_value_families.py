"""`bad_value` family sub-tags: disabling one family silences only that family.

`bad_value` is emitted from ~240 sites. Each module or topic carries its own
`check` sub-tag (`value_yaml`, `value_jinja`, ...). The coarse code is
unchanged, so `disable_checks=["value"]` still silences every family, and a
family token silences only its own sites.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from fsr_playbooks.compiler.errors import CompileError, ErrorCode
from fsr_playbooks.mcp_server.tools_verify import (
    CHECK_GROUPS,
    _finalize,
    _resolve_disabled_codes,
    verify_playbook,
)

PKG_ROOT = Path(__file__).resolve().parents[1]
FAMILIES = sorted(t for t in CHECK_GROUPS if t.startswith("value_"))

# A playbook whose only blocking error is a Jinja reference to a step that does
# not exist (family `value_jinja`). Offline: no warmed catalog needed.
_JINJA_NO_STEP = """\
playbooks:
  - name: P
    steps:
      - name: Start
        type: start
        next: Analyst IP Action
      - name: Analyst IP Action
        type: manual_input
        title: Which IP?
        inputs:
          - name: target_ip
            label: IP address
            kind: ipv4
        options:
          - display: go
            primary: true
            next: Use It
      - name: Use It
        type: set_variable
        vars:
          ip: "{{ vars.steps['Nope'].input.target_ip }}"
"""


def _bv(check: str | None, msg: str = "m") -> dict:
    return {"code": "bad_value", "message": msg, "path": "p", "check": check}


# ---- the catalogue of family tags -------------------------------------------

def test_every_family_token_is_a_disable_group_of_itself():
    assert FAMILIES, "no value_* family groups registered in CHECK_GROUPS"
    for tag in FAMILIES:
        assert CHECK_GROUPS[tag] == frozenset({tag}), tag
        codes, unknown = _resolve_disabled_codes([tag])
        assert codes == frozenset({tag})
        assert unknown == []


def test_coarse_value_group_still_covers_every_bad_value():
    # `value` matches on the code, so it silences every family at once.
    assert CHECK_GROUPS["value"] == frozenset({"bad_value"})


def test_every_literal_family_tag_in_source_is_registered():
    # Any `check="value_..."` literal in the package must be a registered family,
    # so a typo cannot create a tag no toggle can reach.
    used: set[str] = set()
    for path in PKG_ROOT.rglob("*.py"):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "check":
                for sub in ast.walk(node.value):
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str) \
                            and sub.value.startswith("value_"):
                        used.add(sub.value)
    assert used, "no family tags found in source"
    assert used <= set(FAMILIES), sorted(used - set(FAMILIES))


def test_every_bad_value_compile_error_names_its_family():
    # A `CompileError(code=ErrorCode.BAD_VALUE, ...)` with no `check=` would be
    # silenced only by the whole `value` group. Every such site must name one.
    missing: list[str] = []
    for path in PKG_ROOT.rglob("*.py"):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name != "CompileError":
                continue
            kws = {k.arg: k.value for k in node.keywords}
            code = kws.get("code")
            if not (isinstance(code, ast.Attribute) and code.attr == "BAD_VALUE"):
                continue
            if "check" not in kws:
                missing.append(f"{path.relative_to(PKG_ROOT)}:{node.lineno}")
    assert not missing, missing


# ---- unit: the sub-tag decides what _finalize suppresses -------------------

def test_one_family_token_suppresses_only_its_own_sites():
    fixes = [_bv("value_yaml", "yaml"), _bv("value_jinja", "jinja")]
    r = _finalize([], fixes, [], {}, disabled_codes=CHECK_GROUPS["value_yaml"])
    assert r["suppressed_count"] == 1
    assert [f["check"] for f in r["required_fixes"]] == ["value_jinja"]
    assert r["ready_to_push"] is False


def test_coarse_value_suppresses_every_family():
    fixes = [_bv("value_yaml"), _bv("value_jinja"), _bv("value_ref")]
    r = _finalize([], fixes, [], {}, disabled_codes=CHECK_GROUPS["value"])
    assert r["suppressed_count"] == 3
    assert r["ready_to_push"] is True


def test_family_token_does_not_touch_other_subtags():
    # A family toggle never silences a sub-tag of another kind.
    fixes = [_bv("value_jinja"), _bv("picklist_drift")]
    r = _finalize([], fixes, [], {}, disabled_codes=CHECK_GROUPS["value_jinja"])
    assert r["suppressed_count"] == 1
    assert [f["check"] for f in r["required_fixes"]] == ["picklist_drift"]


# ---- integration: a real compile emits a family and the toggle reaches it ----

def test_jinja_family_is_tagged_on_a_real_compile():
    r = verify_playbook(_JINJA_NO_STEP)
    tagged = [f for f in r["required_fixes"]
              if f.get("code") == "bad_value" and f.get("check") == "value_jinja"]
    assert tagged, r["required_fixes"]
    assert r["ready_to_push"] is False


def test_disabling_the_jinja_family_unblocks_it():
    r = verify_playbook(_JINJA_NO_STEP, disable_checks=["value_jinja"])
    assert r["ready_to_push"] is True
    assert r["suppressed_count"] >= 1


@pytest.mark.parametrize("token", ["value_yaml", "value_ref", "value_record"])
def test_an_unrelated_family_leaves_the_jinja_error_blocking(token):
    r = verify_playbook(_JINJA_NO_STEP, disable_checks=[token])
    assert r["ready_to_push"] is False
    assert r["suppressed_count"] == 0


def test_a_compile_error_carries_its_family_in_to_dict():
    e = CompileError(code=ErrorCode.BAD_VALUE, message="x", check="value_lint")
    assert e.to_dict()["check"] == "value_lint"
