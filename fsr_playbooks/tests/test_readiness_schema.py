"""Collection `readiness:` block: validation, the _readiness carrier, and decompile round-trip."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.decompiler import decompile_to_yaml
from fsr_playbooks.compiler.ir import Readiness
from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.compiler.readiness import (
    READINESS_VAR,
    derive_connectors,
    read_readiness,
    readiness_from_carriers,
)

# One connector step with a pinned config and catalog-stamped version (resolver).
CALL = """      - name: Lookup
        type: connector
        next: Done
        connector: activedirectory
        operation: global_search
        config: primary
        params:
          search_object: User
          search_attr_name: SamAccount Name
          search_attr_value: jdoe"""

HEAD = """collection: Readiness Probe
{settings}readiness:
{block}
playbooks:
  - name: Alpha
    steps:
      - {{name: start, type: start, next: Configuration}}
      - name: Configuration
        type: set_variable
        next: Lookup
        vars:
          soc_admin_emails: ["a@example.com"]
{call}
      - {{name: Done, type: end}}
"""

CHECKS = """  connectors: auto
  checks:
    - {id: taxii_on, kind: system_setting, label: TAXII server enabled, setting: taxii, path: status.enabled, equals: true, fix: link}
    - {id: admin_email, kind: setting_changed, setting: soc_admin_emails, not: [soc@example.com], label: SOC admin e-mail changed}
    - {id: sase_group, kind: connector_action, connector: activedirectory, operation: global_search, params: {search_object: User}, label: AD reachable, cost: slow}
    - {id: fgt_feed, kind: manual, label: FortiGate external connector points at the TAXII URL, help: "Security Fabric > External Connectors"}
    - {id: fgt_policy, kind: manual, label: Deny policy uses the feed, after: fgt_feed}
    - {id: block_feed, kind: record_exists, module: system_queries, where: {name: SOAR Auto-Block (IP)}, label: Dataset exists, fix: {run: Alpha}}"""

SETTINGS = "settings:\n  - {name: soc_admin_emails, kind: email_list}\n"


def _yaml(block: str = CHECKS, call: str = CALL, settings: str = SETTINGS) -> str:
    return HEAD.format(settings=settings, block=block, call=call)


def _errors(text: str) -> list[str]:
    _, errs = parse_yaml(text)
    return [e.message for e in errs if e.severity != "warning"]


def _config_step(coll_json: dict, pb: str = "Alpha") -> dict:
    wf = next(w for w in coll_json["data"][0]["workflows"] if w["name"] == pb)
    return next(s for s in wf["steps"] if s["name"] == "Configuration")


def _carrier(coll_json: dict, pb: str = "Alpha") -> dict:
    return json.loads(_config_step(coll_json, pb)["arguments"][READINESS_VAR])


def test_valid_block_compiles_and_carries_wire_shape():
    res = compile_yaml(_yaml(), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    doc = _carrier(res.fsr_json)
    assert doc["v"] == 1
    assert doc["connectors"] == [{"name": "activedirectory", "version": doc["connectors"][0]["version"],
                                  "configs": ["primary"]}]
    assert doc["connectors"][0]["version"]  # stamped from the catalog by the resolver
    checks = {c["id"]: c for c in doc["checks"]}
    assert list(checks) == ["taxii_on", "admin_email", "sase_group", "fgt_feed", "fgt_policy", "block_feed"]
    assert checks["taxii_on"] == {"id": "taxii_on", "kind": "system_setting", "label": "TAXII server enabled",
                                  "fix": "link", "setting": "taxii", "path": "status.enabled", "equals": True}
    assert checks["sase_group"]["expect"] == "ok"
    assert checks["sase_group"]["cost"] == "slow"
    assert checks["fgt_policy"]["after"] == "fgt_feed"
    assert checks["block_feed"]["fix"] == {"run": "Alpha"}
    assert checks["fgt_feed"]["help"] == "Security Fabric > External Connectors"


def test_carrier_is_on_every_configuration_step_and_never_on_others():
    second = """
  - name: Beta
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration
        type: set_variable
        next: Done
        vars:
          other: x
      - {name: Done, type: end}
"""
    res = compile_yaml(_yaml() + second, default_db_path())
    assert res.ok, [e.message for e in res.errors]
    assert READINESS_VAR in _config_step(res.fsr_json, "Alpha")["arguments"]
    assert READINESS_VAR in _config_step(res.fsr_json, "Beta")["arguments"]
    # Both Configuration steps carry the same collection-level document.
    assert _carrier(res.fsr_json, "Alpha") == _carrier(res.fsr_json, "Beta")
    # Non-Configuration steps never carry it.
    for wf in res.fsr_json["data"][0]["workflows"]:
        for st in wf["steps"]:
            if st["name"] != "Configuration":
                assert READINESS_VAR not in st.get("arguments", {})


def test_connectors_none_and_explicit_list():
    res = compile_yaml(_yaml(block="  connectors: none\n  checks: []"), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    assert _carrier(res.fsr_json)["connectors"] == []

    block = "  connectors: [activedirectory, fortigate-firewall]\n  checks: []"
    res = compile_yaml(_yaml(block=block), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    names = [(c["name"], c["version"], c["configs"]) for c in _carrier(res.fsr_json)["connectors"]]
    assert names[0] == ("activedirectory", names[0][1], ["primary"])
    # Named but called by no step: no configs, no version.
    assert names[1] == ("fortigate-firewall", None, [])


def test_no_readiness_block_means_no_carrier():
    text = f"""collection: Readiness Probe
{SETTINGS}playbooks:
  - name: Alpha
    steps:
      - {{name: start, type: start, next: Configuration}}
      - name: Configuration
        type: set_variable
        next: Lookup
        vars:
          soc_admin_emails: ["a@example.com"]
{CALL}
      - {{name: Done, type: end}}
"""
    res = compile_yaml(text, default_db_path())
    assert res.ok, [e.message for e in res.errors]
    assert READINESS_VAR not in _config_step(res.fsr_json)["arguments"]
    coll, errs = parse_yaml(text)
    assert not [e for e in errs if e.severity != "warning"]
    assert coll.readiness is None


@pytest.mark.parametrize("block,fragment", [
    ("  checks: [{id: a, kind: flying_car, label: x}]", "kind must be one of"),
    ("  checks: [{id: a, kind: system_setting, label: x, setting: taxii, path: p}]",
     "missing required key equals"),
    ("  checks: [{id: a, kind: manual}]", "missing required key label"),
    ("  checks: [{id: a, kind: manual, label: x}, {id: a, kind: manual, label: y}]", "duplicate check id"),
    ("  checks: [{id: Bad-ID, kind: manual, label: x}]", "check id must match"),
    ("  checks: [{id: a, kind: manual, label: x, after: ghost}]", "after names unknown check 'ghost'"),
    ("  checks: [{id: a, kind: manual, label: x, after: b}, {id: b, kind: manual, label: y, after: a}]",
     "form a cycle"),
    ("  checks: [{id: a, kind: manual, label: x, after: a}]", "form a cycle"),
    ("  checks: [{id: a, kind: setting_changed, setting: nobody, not: [x], label: x}]",
     "is not a Configuration var"),
    ("  checks: [{id: a, kind: manual, label: x, fix: {run: Ghost Playbook}}]",
     "not a playbook in this collection"),
    ("  checks: [{id: a, kind: manual, label: x, fix: {url: https://example.com}}]", "fix.url must be"),
    ("  checks: [{id: a, kind: manual, label: x, fix: {url: //evil.example.com}}]", "fix.url must be"),
    ("  checks: [{id: a, kind: manual, label: x, fix: maybe}]", "fix must be"),
    ("  checks: [{id: a, kind: manual, label: x, cost: medium}]", "cost must be fast or slow"),
    ("  checks: [{id: a, kind: manual, label: x, applies_to: [all]}]", "unknown key(s) applies_to"),
    ("  checks: [{id: a, kind: manual, label: x, setting: soc_admin_emails}]", "unknown key(s) setting"),
    ("  connectors: [a, a]\n  checks: []", "twice"),
    ("  connectors: 42\n  checks: []", "must be auto, none"),
    ("  bogus: 1", "unknown readiness key(s) bogus"),
    ("  checks: [{id: a, kind: manual, label: x, group: ''}]", "group must be a non-empty string"),
    ("  checks: [{id: a, kind: manual, label: x, group: 3}]", "group must be a non-empty string"),
    ("  checks: [{id: a, kind: record_exists, module: alerts, label: x, min: 0}]", "min must be a whole number"),
    ("  checks: [{id: a, kind: record_exists, module: alerts, label: x, min: two}]", "min must be a whole number"),
    ("  checks: [{id: a, kind: record_exists, module: alerts, label: x, where: {}}]", "where must be a non-empty"),
    ("  checks: [{id: a, kind: record_exists, label: x}]", "missing required key module"),
    ("  checks: [{id: a, kind: global_variable, label: x}]", "missing required key name"),
    ("  checks: [{id: a, kind: global_variable, name: V, not: x, label: x}]", "not must be a list"),
    ("  checks: [{id: a, kind: role_permission, role: R, label: x}]", "missing required key module"),
    ("  checks: [{id: a, kind: role_permission, role: R, module: alerts, grants: [fly], label: x}]",
     "grants must list any of"),
    ("  checks: [{id: a, kind: connector_action, connector: c, operation: o, expect: maybe, label: x}]",
     "expect must be ok or error"),
    ("  checks: [{id: a, kind: manual, label: x, useCase: Z}]", "unknown use case(s) Z"),
    ("  connectors: [{name: c, useCase: Z}]", "unknown use case(s) Z"),
    ("  connectors: [{name: c, configs: [x]}]", "unknown key(s) configs"),
    ("  useCases: {A: x}", "must be a list of use case mappings"),
    ("  useCases: [{label: x}]", "a use case needs an id"),
    ("  useCases: [{id: A}, {id: A}]", "duplicate use case id"),
    ("  useCases: [{id: A, playbook: x}]", "unknown key(s) playbook"),
    ("  useCases: [{id: A, default: maybe}]", "default must be on or off"),
    ("  useCases: [{id: A, requires: [B]}]", "which is not another use case"),
    ("  useCases: [{id: A, schedules: nightly}]", "schedules must be a list of names"),
    ("  useCases: [{id: A, overview: {metrics: [{label: x}]}}]", "a metric needs a label and a module"),
    ("  useCases: [{id: A, overview: {metrics: [{label: x, module: alerts, tone: loud}]}}]",
     "tone must be one of"),
    ("  useCases: [{id: A, overview: {metrics: [{label: x, module: alerts, filters: [{field: name}]}]}}]",
     "filters must be a list of"),
    ("  useCases: [{id: A, overview: {steps: [{title: x, tab: nowhere}]}}]", "tab must be one of"),
    ("  useCases: [{id: A, overview: {actions: [{label: x}]}}]", "an action is a playbook name"),
])
def test_readiness_block_errors_are_clear(block, fragment):
    msgs = _errors(_yaml(block=block))
    assert any(fragment in m for m in msgs), msgs


def test_author_cannot_write_the_reserved_carrier_var():
    text = _yaml().replace("          soc_admin_emails: [\"a@example.com\"]",
                           f"          soc_admin_emails: [\"a@example.com\"]\n          {READINESS_VAR}: x")
    msgs = _errors(text)
    assert any("reserved" in m for m in msgs), msgs


def test_readiness_needs_a_configuration_step():
    text = """collection: No Config
readiness:
  checks:
    - {id: a, kind: manual, label: x}
playbooks:
  - name: Alpha
    steps:
      - {name: start, type: start, next: Done}
      - {name: Done, type: end}
"""
    msgs = _errors(text)
    assert any("needs a Configuration step" in m for m in msgs), msgs


def test_derive_connectors_skips_builtins_and_sorts():
    steps = [
        SimpleNamespace(type="connector", arguments={"connector": "zeta"}),
        SimpleNamespace(type="connector", arguments={"connector": "alpha"}),
        SimpleNamespace(type="connector", arguments={"connector": "code-snippet"}),
        SimpleNamespace(type="connector", arguments={"connector": "cyops_utilities"}),
        SimpleNamespace(type="set_variable", arguments={"connector": "not-a-connector"}),
        SimpleNamespace(type="end", arguments={}),
    ]
    pb = SimpleNamespace(name="p", steps=steps)
    assert derive_connectors([pb]) == ["alpha", "zeta"]


def test_decompile_round_trips_the_readiness_block():
    db = default_db_path()
    first = compile_yaml(_yaml(), db)
    assert first.ok, [e.message for e in first.errors]
    authored = decompile_to_yaml(first.fsr_json, db, layout=False)
    assert "readiness:" in authored
    assert READINESS_VAR not in authored
    # connectors is auto because the list equals what the playbooks derive.
    assert "connectors: auto" in authored
    again = compile_yaml(authored, db)
    assert again.ok, [e.message for e in again.errors]
    assert _carrier(again.fsr_json) == _carrier(first.fsr_json)
    # A second decompile is stable, and the expect key comes back out.
    assert decompile_to_yaml(again.fsr_json, db, layout=False) == authored
    assert "expect" not in authored


def test_decompile_keeps_an_explicit_connector_list():
    db = default_db_path()
    block = "  connectors: [activedirectory, fortigate-firewall]\n  checks: []"
    first = compile_yaml(_yaml(block=block), db)
    assert first.ok, [e.message for e in first.errors]
    authored = decompile_to_yaml(first.fsr_json, db, layout=False)
    assert "- activedirectory" in authored and "- fortigate-firewall" in authored
    again = compile_yaml(authored, db)
    assert again.ok, [e.message for e in again.errors]
    assert _carrier(again.fsr_json) == _carrier(first.fsr_json)


def test_decompile_writes_connectors_none_for_an_empty_explicit_list():
    db = default_db_path()
    # Explicit none while a step calls a connector: the list is [] and differs from auto.
    first = compile_yaml(_yaml(block="  connectors: none\n  checks: []"), db)
    assert first.ok, [e.message for e in first.errors]
    authored = decompile_to_yaml(first.fsr_json, db, layout=False)
    assert "connectors: none" in authored


def test_readiness_from_carriers_reads_the_first_decodable_one():
    doc = {"v": 1, "connectors": [{"name": "x", "version": None, "configs": []}],
           "checks": [{"id": "c", "kind": "connector_action", "label": "l", "connector": "x",
                       "operation": "op", "expect": "ok"}]}
    assert read_readiness("not json") is None
    out = readiness_from_carriers([json.dumps(doc)], [])
    assert out == Readiness(connectors=["x"], checks=[
        {"id": "c", "kind": "connector_action", "label": "l", "connector": "x", "operation": "op"}])
    assert readiness_from_carriers([], []) is None


def test_record_exists_takes_min_and_an_optional_where():
    block = """  connectors: none
  checks:
    - {id: managers, kind: record_exists, module: ztpf_managers, min: 1, label: At least one manager}
    - {id: devices, kind: record_exists, module: ztpf_devices, where: {status: Online}, min: 3, label: Three devices}"""
    res = compile_yaml(_yaml(block=block), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    checks = _carrier(res.fsr_json)["checks"]
    assert checks[0] == {"id": "managers", "kind": "record_exists", "label": "At least one manager",
                         "module": "ztpf_managers", "min": 1}
    assert checks[1]["where"] == {"status": "Online"} and checks[1]["min"] == 3


def test_a_check_carries_its_group():
    block = """  connectors: none
  checks:
    - {id: fgt_feed, kind: manual, label: Feed set, group: FortiGate}"""
    res = compile_yaml(_yaml(block=block), default_db_path())
    assert res.ok, [e.message for e in res.errors]
    assert _carrier(res.fsr_json)["checks"][0]["group"] == "FortiGate"


def test_fix_url_takes_an_app_path():
    block = """  connectors: none
  checks:
    - {id: a, kind: manual, label: A, fix: {url: /modules/alerts}}
    - {id: b, kind: manual, label: B, fix: {url: "#/modules/alerts"}}"""
    res = compile_yaml(_yaml(block=block), default_db_path())
    assert res.ok, [e.message for e in res.errors]


USE_CASES = """  connectors: [{name: activedirectory, useCase: [A, B]}, smtp]
  useCases:
    - id: A
      label: Block addresses
      summary: Blocks what an analyst approves.
      default: on
      playbooks: [Alpha]
      overview:
        metrics:
          - {label: Open alerts, module: alerts, filters: [{field: status.itemValue, value: Open}], tone: warn}
        actions: [{playbook: Alpha, label: Start}]
        steps: [{title: Try it, text: Start Alpha., tab: actions}]
    - {id: B, default: off, requires: [A], playbooks: ["collection:Other"], schedules: [Nightly sync]}
  checks:
    - {id: fmg-name, kind: global_variable, name: FMG_Name, not: ["<name>"], label: Name is set, useCase: A}
    - {id: demo-ready, kind: global_variable, name: Demo_Status, starts: READY, label: Demo is ready, fix: {run: Other Setup}}
    - {id: grants, kind: role_permission, role: Operator, module: alerts, grants: [read, update], label: Can work alerts, useCase: [A, B]}
    - {id: refused, kind: connector_action, connector: activedirectory, operation: global_search, expect: error, label: Bad search is refused}"""


def test_use_cases_compile_to_what_the_panel_reads_and_round_trip():
    db = default_db_path()
    first = compile_yaml(_yaml(block=USE_CASES), db)
    assert first.ok, [e.message for e in first.errors]
    doc = _carrier(first.fsr_json)
    # A bare on/off is a YAML boolean; the panel reads the word.
    assert [(u["id"], u["default"]) for u in doc["useCases"]] == [("A", "on"), ("B", "off")]
    assert doc["useCases"][0]["overview"]["steps"][0]["tab"] == "actions"
    assert [(c["name"], c.get("useCase")) for c in doc["connectors"]] == [
        ("activedirectory", ["A", "B"]), ("smtp", None)]
    by_id = {c["id"]: c for c in doc["checks"]}
    assert by_id["fmg-name"]["useCase"] == "A"
    assert by_id["demo-ready"]["starts"] == "READY"
    assert by_id["refused"]["expect"] == "error"
    authored = decompile_to_yaml(first.fsr_json, db, layout=False)
    again = compile_yaml(authored, db)
    assert again.ok, [e.message for e in again.errors]
    assert _carrier(again.fsr_json) == doc


def test_fix_run_outside_the_collection_needs_a_use_case_that_reaches_it():
    check = "\n  checks: [{id: a, kind: manual, label: x, fix: {run: Elsewhere}}]"
    assert not _errors(_yaml(block="  useCases: [{id: A, playbooks: [Elsewhere]}]" + check))
    msgs = _errors(_yaml(block="  useCases: [{id: A, playbooks: [Alpha]}]" + check))
    assert any("not a playbook in this collection" in m for m in msgs), msgs


def test_a_document_without_use_cases_keeps_its_shape():
    res = compile_yaml(_yaml(), default_db_path())
    doc = _carrier(res.fsr_json)
    assert list(doc) == ["v", "connectors", "checks"]
    assert all("useCase" not in c for c in doc["connectors"])
