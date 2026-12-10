"""Collection `settings:` block: validation, the _settings_schema carrier, and decompile round-trip."""
from __future__ import annotations

import json

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.decompiler import decompile_to_yaml
from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.compiler.settings import (
    SCHEMA_VAR,
    read_schema,
    settings_from_carriers,
)

HEAD = """collection: Settings Probe
settings:
{settings}
playbooks:
  - name: Alpha
    steps:
      - name: start
        type: start
        next: Configuration
      - name: Configuration
        type: set_variable
        next: Done
        vars:
{vars}
      - name: Done
        type: end
"""

SETTINGS = """  - {name: soc_admin_emails, kind: email_list, label: SOC admins, tooltip: who gets mail}
  - {name: fg_critical, kind: integer, min: 0, max: 100}
  - {name: initial_block_seconds, kind: duration, unit: hours, min: 1, max: 168}
  - {name: mode, kind: select, options: [a, b]}
  - {name: sase_group, kind: text, visible_when: {setting: mode, equals: a}}
  - {name: enabled, kind: boolean}
  - {name: probe_ip, kind: ipv4}
  - {name: notes, kind: textarea}"""

VARS = """          soc_admin_emails: ["a@example.com"]
          fg_critical: 50
          initial_block_seconds: 2
          mode: a
          sase_group: grp
          enabled: true
          probe_ip: 192.0.2.5
          notes: hello
          tmpl: "{{ arrow.utcnow() }}\""""


def _yaml(settings: str = SETTINGS, vars_: str = VARS) -> str:
    return HEAD.format(settings=settings, vars=vars_)


def _errors(text: str) -> list[str]:
    _, errs = parse_yaml(text)
    return [e.message for e in errs if e.severity != "warning"]


def _config_step(coll_json: dict, pb: str = "Alpha") -> dict:
    wf = next(w for w in coll_json["data"][0]["workflows"] if w["name"] == pb)
    return next(s for s in wf["steps"] if s["name"] == "Configuration")


def test_valid_block_compiles_and_carries_schema():
    res = compile_yaml(_yaml(), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    step = _config_step(res.fsr_json)
    assert step["arguments"]["fg_critical"] == 50  # plain var untouched
    raw = step["arguments"][SCHEMA_VAR]
    doc = json.loads(raw)
    assert doc["v"] == 1
    by_name = {e["name"]: e for e in doc["settings"]}
    assert set(by_name) == {"soc_admin_emails", "fg_critical", "initial_block_seconds",
                            "mode", "sase_group", "enabled", "probe_ip", "notes"}
    assert by_name["fg_critical"] == {"name": "fg_critical", "kind": "integer", "label": "fg_critical",
                                      "min": 0, "max": 100, "read_only": False, "order": 2}
    assert by_name["initial_block_seconds"]["unit"] == "hours"
    assert by_name["mode"]["options"] == ["a", "b"]
    assert by_name["sase_group"]["visible_when"] == {"setting": "mode", "equals": "a"}
    assert by_name["soc_admin_emails"]["tooltip"] == "who gets mail"
    assert [e["order"] for e in doc["settings"]] == list(range(1, 9))


def test_jinja_value_is_read_only_and_not_checked():
    settings = "  - {name: tmpl, kind: text}"
    res = compile_yaml(_yaml(settings=settings), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    entries = read_schema(_config_step(res.fsr_json)["arguments"][SCHEMA_VAR])
    assert entries == [{"name": "tmpl", "kind": "text", "label": "tmpl", "read_only": True, "order": 1}]


def test_schema_only_on_steps_that_carry_a_setting():
    text = """collection: Two Pbs
settings:
  - {name: fg_critical, kind: integer}
playbooks:
  - name: Alpha
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration
        type: set_variable
        next: Done
        vars: {fg_critical: 1}
      - {name: Done, type: end}
  - name: Beta
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration
        type: set_variable
        next: Done
        vars: {other: x}
      - {name: Done, type: end}
"""
    res = compile_yaml(text, default_db_path())
    assert res.ok, [e.message for e in res.errors]
    assert SCHEMA_VAR in _config_step(res.fsr_json, "Alpha")["arguments"]
    assert SCHEMA_VAR not in _config_step(res.fsr_json, "Beta")["arguments"]


@pytest.mark.parametrize("settings,fragment", [
    ("  - {name: nobody, kind: integer}", "not a var of any Configuration step"),
    ("  - {name: fg_critical, kind: integer, min: 5, max: 1}", "min (5) is above max (1)"),
    ("  - {name: fg_critical, kind: float}", "kind must be one of"),
    ("  - {name: fg_critical, kind: integer, applies_to: [all]}", "unknown setting key"),
    ("  - {name: mode, kind: select}", "needs options"),
    ("  - {name: mode, kind: select, options: [a, a]}", "distinct strings"),
    ("  - {name: fg_critical, kind: integer}\n  - {name: fg_critical, kind: integer}", "duplicate setting"),
    ("  - {name: fg_critical, kind: integer, unit: hours}", "unit applies to duration only"),
    ("  - {name: initial_block_seconds, kind: duration}", "duration needs unit"),
    ("  - {name: mode, kind: select, options: [a], visible_when: {setting: ghost, equals: 1}}",
     "visible_when names unknown setting"),
    ("  - {name: 1bad, kind: text}", "setting name must be an identifier"),
])
def test_settings_block_errors_are_clear(settings, fragment):
    text = _yaml(settings=settings, vars_="          fg_critical: 50\n          mode: a\n          initial_block_seconds: 2")
    msgs = _errors(text)
    assert any(fragment in m for m in msgs), msgs


def test_literal_value_must_fit_its_kind():
    settings = "  - {name: fg_critical, kind: integer, min: 0, max: 100}"
    msgs = _errors(_yaml(settings=settings, vars_="          fg_critical: 500"))
    assert any("is above max 100" in m for m in msgs), msgs
    msgs = _errors(_yaml(settings=settings, vars_='          fg_critical: "many"'))
    assert any("must be an integer" in m for m in msgs), msgs


def test_email_and_ipv4_values_are_checked():
    msgs = _errors(_yaml(settings="  - {name: probe_ip, kind: ipv4}", vars_='          probe_ip: "192.0.2.x"'))
    assert any("must be an IPv4 address" in m for m in msgs), msgs
    msgs = _errors(_yaml(settings="  - {name: soc_admin_emails, kind: email_list}",
                         vars_='          soc_admin_emails: ["not-an-address"]'))
    assert any("must be a list of e-mail addresses" in m for m in msgs), msgs


def test_author_cannot_write_the_reserved_carrier_var():
    msgs = _errors(_yaml(vars_=VARS + f"\n          {SCHEMA_VAR}: x"))
    assert any("reserved" in m for m in msgs), msgs


def test_decompile_round_trips_the_settings_block():
    db = default_db_path()
    first = compile_yaml(_yaml(), db)
    assert first.ok, [e.message for e in first.errors]
    authored = decompile_to_yaml(first.fsr_json, db, layout=False)
    assert "settings:" in authored
    assert SCHEMA_VAR not in authored
    again = compile_yaml(authored, db)
    assert again.ok, [e.message for e in again.errors]
    def _shape(step: dict) -> dict:
        return {k: v for k, v in step.items() if k not in ("uuid", "top", "left")}

    assert _shape(_config_step(again.fsr_json)) == _shape(_config_step(first.fsr_json))
    # Second decompile is stable: the schema comes back identical.
    assert decompile_to_yaml(again.fsr_json, db, layout=False) == authored


def test_settings_from_carriers_union_orders_and_drops_read_only():
    a = json.dumps({"v": 1, "settings": [
        {"name": "b", "kind": "text", "label": "b", "read_only": True, "order": 2},
        {"name": "a", "kind": "integer", "label": "a", "min": 1, "read_only": False, "order": 1},
    ]})
    b = {"v": 1, "settings": [{"name": "b", "kind": "text", "label": "b", "read_only": False, "order": 2}]}
    out = settings_from_carriers([a, b])
    assert [(s.name, s.order) for s in out] == [("a", 1), ("b", 2)]
    assert out[0].min == 1


def test_no_settings_means_no_carrier_and_no_settings_key():
    text = _yaml(settings="").replace("settings:\n\n", "")
    res = compile_yaml(text, default_db_path())
    assert res.ok, [e.message for e in res.errors]
    assert SCHEMA_VAR not in _config_step(res.fsr_json)["arguments"]
    coll, errs = parse_yaml(text)
    assert not [e for e in errs if e.severity != "warning"]
    assert coll.settings == []
