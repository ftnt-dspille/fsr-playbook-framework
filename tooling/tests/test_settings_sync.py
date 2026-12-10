"""Drift guard and pull-settings: box Configuration vars vs the settings YAML.

Offline: the live collection is a wire-shaped dict; the client is a stub.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from settings_sync import (
    box_config_vars,
    diff_config_vars,
    format_drifts,
    rewrite_yaml_from_box,
    yaml_config_vars,
)

from fsr_playbooks.compiler.parser import parse_yaml
from tooling import cli

YAML = """# Settings for the probe collection.
collection: Probe Settings
settings:
  - {name: fg_critical, kind: integer, min: 0, max: 100}
  - {name: sase_group, kind: text}
playbooks:
  - name: Alpha
    steps:
      - {name: start, type: start, next: Configuration}
      - name: Configuration   # operator-tuned
        type: set_variable
        next: Done
        vars:
          fg_critical: 50     # the threshold
          sase_group: grp
      - {name: Done, type: end}
"""


def _box(alpha_vars: dict, extra_connector: bool = False) -> dict:
    steps = [
        {"name": "start", "arguments": {}, "stepType": "/api/3/workflow_step_types/b348f017-9a94-471f-87f8-ce88b6a7ad62"},
        {"name": "Configuration",
         "arguments": {**alpha_vars, "_settings_schema": '{"v":1,"settings":[]}'},
         "stepType": "/api/3/workflow_step_types/04d0cf46-b6a8-42c4-8683-60a7eaa69e8f"},
    ]
    if extra_connector:
        steps.append({"name": "Configuration",
                      "arguments": {"connector": "cyops_utilities", "operation": "no_op"},
                      "stepType": "/api/3/workflow_step_types/0bfed618-0316-11e7-93ae-92361f002671"})
    return {"type": "workflow_collections", "data": [{
        "name": "Probe Settings", "uuid": "u1",
        "workflows": [{"name": "Alpha", "steps": steps}],
    }]}


def _coll():
    coll, errors = parse_yaml(YAML)
    assert coll is not None, [e.message for e in errors]
    return coll


def test_yaml_and_box_vars_ignore_metadata_keys():
    assert yaml_config_vars(_coll()) == {"Alpha": {"fg_critical": 50, "sase_group": "grp"}}
    assert box_config_vars(_box({"fg_critical": 50, "sase_group": "grp"})) == {
        "Alpha": {"fg_critical": 50, "sase_group": "grp"}}


def test_box_connector_step_named_configuration_is_not_a_settings_step():
    got = box_config_vars(_box({"fg_critical": 50}, extra_connector=True))
    assert got == {"Alpha": {"fg_critical": 50}}


def test_identical_values_are_not_drift():
    assert diff_config_vars(yaml_config_vars(_coll()),
                            box_config_vars(_box({"fg_critical": 50, "sase_group": "grp"}))) == []


def test_changed_and_box_only_are_drift_but_yaml_only_is_not():
    yaml_vars = {"Alpha": {"fg_critical": 50, "new_in_yaml": 1}}
    box_vars = {"Alpha": {"fg_critical": 75, "box_extra": "x"}}
    drifts = diff_config_vars(yaml_vars, box_vars)
    assert sorted((d.var, d.kind) for d in drifts) == [("box_extra", "box_only"), ("fg_critical", "changed")]
    text = format_drifts(drifts)
    assert "yaml=50" in text and "box=75" in text
    assert "only on the box" in text
    assert "new_in_yaml" not in text


def test_playbooks_missing_on_either_side_are_skipped():
    assert diff_config_vars({"A": {"x": 1}}, {"B": {"x": 2}}) == []


def test_rewrite_takes_box_values_and_keeps_comments():
    box_vars = {"Alpha": {"fg_critical": 75, "box_extra": "added"}}
    new_text, n = rewrite_yaml_from_box(YAML, box_vars)
    assert n == 2
    assert "# Settings for the probe collection." in new_text
    assert "# operator-tuned" in new_text
    assert "# the threshold" in new_text
    assert "fg_critical: 75" in new_text
    assert "sase_group: grp" in new_text  # not on the box side: left alone
    assert "box_extra: added" in new_text
    coll, errors = parse_yaml(new_text)
    assert coll is not None, [e.message for e in errors]
    assert yaml_config_vars(coll)["Alpha"]["fg_critical"] == 75


def test_rewrite_is_a_no_op_when_values_match():
    new_text, n = rewrite_yaml_from_box(YAML, {"Alpha": {"fg_critical": 50, "sase_group": "grp"}})
    assert n == 0


class _Stub:
    pass


def _args(**kw) -> argparse.Namespace:
    base = dict(input="unused.yaml", take_box=False, overwrite_box=False)
    base.update(kw)
    return argparse.Namespace(**base)


def test_guard_refuses_with_diff_by_default(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 75, "sase_group": "grp"}))
    rc = cli._settings_drift_guard(_args(), _coll(), _Stub())
    assert rc == 3
    err = capsys.readouterr().err
    assert "refusing to push" in err and "--take-box" in err and "--overwrite-box" in err
    assert "fg_critical" in err and "box=75" in err


def test_guard_passes_when_box_matches_or_is_absent(monkeypatch):
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 50, "sase_group": "grp"}))
    assert cli._settings_drift_guard(_args(), _coll(), _Stub()) is None
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: None)
    assert cli._settings_drift_guard(_args(), _coll(), _Stub()) is None


def test_take_box_rewrites_the_file_then_pushes_again(monkeypatch, tmp_path: Path):
    path = tmp_path / "probe.yaml"
    path.write_text(YAML)
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 75, "sase_group": "grp"}))
    seen: list[bool] = []

    def fake_push(ns):
        seen.append(getattr(ns, "_settings_synced", False))
        return 0

    monkeypatch.setattr(cli, "cmd_push", fake_push)
    rc = cli._settings_drift_guard(_args(input=str(path), take_box=True), _coll(), _Stub())
    assert rc == 0 and seen == [True]
    assert "fg_critical: 75" in path.read_text()
    assert "# operator-tuned" in path.read_text()


def test_take_box_refuses_compiled_json_input(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 75}))
    rc = cli._settings_drift_guard(_args(input=str(tmp_path / "x.json"), take_box=True), _coll(), _Stub())
    assert rc == 3
    assert "rewrites a YAML file" in capsys.readouterr().err


def test_pull_settings_writes_box_values_into_the_yaml(monkeypatch, tmp_path: Path, capsys):
    path = tmp_path / "probe.yaml"
    path.write_text(YAML)
    monkeypatch.setattr(cli, "_instance_client", lambda name: _Stub())
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 80, "sase_group": "grp"}))
    rc = cli.cmd_pull_settings(argparse.Namespace(input=str(path), instance="92"))
    assert rc == 0
    text = path.read_text()
    assert "fg_critical: 80" in text and "# the threshold" in text
    assert "pull-settings: 1 value(s) written" in capsys.readouterr().err


def test_pull_settings_reports_nothing_to_do_and_fails_on_missing_collection(monkeypatch, tmp_path: Path, capsys):
    path = tmp_path / "probe.yaml"
    path.write_text(YAML)
    monkeypatch.setattr(cli, "_instance_client", lambda name: _Stub())
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 50, "sase_group": "grp"}))
    assert cli.cmd_pull_settings(argparse.Namespace(input=str(path), instance="92")) == 0
    assert "already matches" in capsys.readouterr().err
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: None)
    assert cli.cmd_pull_settings(argparse.Namespace(input=str(path), instance="92")) == 1


def test_pull_settings_refuses_a_yaml_that_does_not_parse(monkeypatch, tmp_path: Path, capsys):
    path = tmp_path / "bad.yaml"
    path.write_text("collection: X\nplaybooks: []\n")
    monkeypatch.setattr(cli, "_instance_client", lambda name: _Stub())
    assert cli.cmd_pull_settings(argparse.Namespace(input=str(path), instance="92")) == 1
    assert "fix the YAML errors" in capsys.readouterr().err



# --- typed values: "2" and 2 are one integer or duration setting -------------

def test_integer_setting_string_on_the_box_is_not_drift():
    from settings_sync import same_value
    assert same_value("2", 2, "integer") and same_value(2, "2", "duration")
    assert not same_value("2", 3, "integer")
    # Other kinds keep exact comparison: a text "2" is not the number 2.
    assert not same_value("2", 2, "text")
    coll = _coll()
    from settings_sync import setting_kinds
    kinds = setting_kinds(coll)
    assert kinds == {"fg_critical": "integer", "sase_group": "text"}
    assert diff_config_vars({"Alpha": {"fg_critical": 50}}, {"Alpha": {"fg_critical": "50"}}, kinds) == []
    assert diff_config_vars({"Alpha": {"fg_critical": 50}}, {"Alpha": {"fg_critical": "50"}}) != []


def test_rewrite_keeps_the_yaml_integer_when_the_box_has_the_same_number_as_a_string():
    from settings_sync import setting_kinds
    kinds = setting_kinds(_coll())
    text, n = rewrite_yaml_from_box(YAML, {"Alpha": {"fg_critical": "50", "sase_group": "grp"}}, kinds)
    assert n == 0 and text == YAML


def test_rewrite_writes_integers_unquoted():
    from settings_sync import setting_kinds
    kinds = setting_kinds(_coll())
    text, n = rewrite_yaml_from_box(YAML, {"Alpha": {"fg_critical": "80", "sase_group": "grp"}}, kinds)
    assert n == 1
    assert "fg_critical: 80" in text and "'80'" not in text and '"80"' not in text


def test_pull_settings_dry_run_reports_and_writes_nothing(monkeypatch, tmp_path: Path, capsys):
    path = tmp_path / "probe.yaml"
    path.write_text(YAML)
    monkeypatch.setattr(cli, "_instance_client", lambda name: _Stub())
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": 80, "sase_group": "grp"}))
    rc = cli.cmd_pull_settings(argparse.Namespace(input=str(path), instance="92", dry_run=True))
    assert rc == 0
    assert path.read_text() == YAML
    err = capsys.readouterr().err
    assert "would be written" in err and "nothing written" in err


def test_pull_settings_dry_run_says_already_matches_when_types_differ_only(monkeypatch, tmp_path: Path, capsys):
    path = tmp_path / "probe.yaml"
    path.write_text(YAML)
    monkeypatch.setattr(cli, "_instance_client", lambda name: _Stub())
    monkeypatch.setattr(cli, "_fetch_live_collection", lambda client, ident: _box({"fg_critical": "50", "sase_group": "grp"}))
    assert cli.cmd_pull_settings(argparse.Namespace(input=str(path), instance="92", dry_run=True)) == 0
    assert "already matches" in capsys.readouterr().err
    assert path.read_text() == YAML
