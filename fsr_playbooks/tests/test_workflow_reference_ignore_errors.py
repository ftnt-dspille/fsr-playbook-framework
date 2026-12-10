"""`ignore_errors` on a workflow_reference step is step-level, not a child argument.

FortiSOAR reads it beside `workflowReference` (that is where Fortinet's own
solution packs put it). It used to be swept into the child's `arguments`, so the
step failed the parent on a child error despite `ignore_errors: true`.
"""
from __future__ import annotations

import yaml

from fsr_playbooks._db import PACKAGED_SLIM_DB
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.decompiler import decompile_to_yaml

SRC = """
collection: WR Ignore Errors
playbooks:
  - name: Parent
    steps:
      - name: Start
        type: start
        next: Call Child
      - name: Call Child
        type: workflow_reference
        target: Child
        apply_async: false
        ignore_errors: true
        reason: keep going
        next: Done
      - name: Done
        type: end
  - name: Child
    parameters: [reason]
    steps:
      - name: Start
        type: start
        next: Done
      - name: Done
        type: end
"""


def _call_child_args(fsr_json):
    for coll in fsr_json["data"]:
        for wf in coll["workflows"]:
            if wf["name"] == "Parent":
                for s in wf["steps"]:
                    if s["name"] == "Call Child":
                        return s["arguments"]
    raise AssertionError("Call Child step not found")


def test_ignore_errors_is_step_level_not_a_child_argument():
    res = compile_yaml(SRC, PACKAGED_SLIM_DB)
    assert res.ok, res.errors
    a = _call_child_args(res.fsr_json)
    assert a.get("ignore_errors") is True
    assert "ignore_errors" not in (a.get("arguments") or {})
    assert a["arguments"] == {"reason": "keep going"}


def test_ignore_errors_round_trips_through_decompile():
    res = compile_yaml(SRC, PACKAGED_SLIM_DB)
    doc = yaml.safe_load(decompile_to_yaml(res.fsr_json, PACKAGED_SLIM_DB))
    parent = next(p for p in doc["playbooks"] if p["name"] == "Parent")
    step = next(s for s in parent["steps"] if s["name"] == "Call Child")
    assert step.get("ignore_errors") is True
