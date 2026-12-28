"""Every start-step form compiles to a bound trigger, or is refused; never a dead playbook.

A blocked playbook (a lint error stops the compile before the resolver runs) keeps its
steps unbound: ``stepType`` is null and ``arguments`` empty. Emitting that stores a
playbook whose trigger cannot fire. These tests pin three things: each trigger form
compiles with a real step type and arguments; the emitter refuses an unbound step; and
``resolve_step_types`` binds a blocked playbook so a probe push can still run it.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from fsr_playbooks.compiler.emitter import UnboundStepError, emit
from fsr_playbooks.compiler.parser import parse_yaml
from fsr_playbooks.compiler.pipeline import compile_yaml, resolve_step_types

DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"

TRIGGER_FORMS = {
    "plain": "      - name: trigger\n        type: start\n        next: Done\n",
    "start_module": "      - name: trigger\n        type: start\n        module: alerts\n        next: Done\n",
    "start_on_create": "      - name: trigger\n        type: start_on_create\n        module: alerts\n        next: Done\n",
    "start_on_update": "      - name: trigger\n        type: start_on_update\n        module: alerts\n        next: Done\n",
    "start_on_delete": "      - name: trigger\n        type: start_on_delete\n        module: alerts\n        next: Done\n",
    "api_endpoint": "      - name: trigger\n        type: api_endpoint\n        next: Done\n",
}
TAIL = "      - name: Done\n        type: end\n"


def _playbook(name: str, steps: str) -> str:
    return f"collection: {name}\nplaybooks:\n  - name: {name}\n    is_active: true\n    steps:\n{steps}{TAIL}"


def _steps_by_name(fsr_json: dict) -> dict:
    wf = [w for c in fsr_json["data"] for w in c["workflows"]][0]
    return {s["name"]: s for s in wf["steps"]}


@pytest.mark.parametrize("form", sorted(TRIGGER_FORMS))
def test_trigger_form_compiles_to_bound_trigger(form):
    r = compile_yaml(_playbook(f"Trigger {form}", TRIGGER_FORMS[form]), DB)
    assert r.ok, [str(e.message) for e in r.errors]
    trigger = _steps_by_name(r.fsr_json)["trigger"]
    assert trigger["stepType"], f"{form}: trigger has no stepType"
    assert trigger["arguments"], f"{form}: trigger has empty arguments"


@pytest.mark.parametrize("form", sorted(TRIGGER_FORMS))
def test_trigger_form_emits_no_null_step_type(form):
    r = compile_yaml(_playbook(f"Emit {form}", TRIGGER_FORMS[form]), DB)
    assert r.ok
    for name, step in _steps_by_name(r.fsr_json).items():
        assert step["stepType"], f"{form}: step {name!r} emitted with null stepType"


# Probe-13 shape: a decision that renders an int, which lint blocks before the resolver.
BLOCKED_DECISION = """      - name: trigger
        type: start
        next: Set count
      - name: Set count
        type: set_variable
        next: Branch
        vars:
          count: 0
      - name: Branch
        type: decision
        conditions:
          - display: has_items
            when: "{{ vars.count }}"
            next: Branch yes
          - display: none
            when: "{{ vars.count == 0 }}"
            next: Branch no
      - name: Branch yes
        type: set_variable
        next: Done
        vars:
          verdict: "has items"
      - name: Branch no
        type: set_variable
        next: Done
        vars:
          verdict: "none"
"""


def _blocked_ir():
    text = _playbook("Blocked decision", BLOCKED_DECISION)
    coll, errs = parse_yaml(text)
    assert coll is not None and not errs
    return text, coll


def test_blocked_playbook_refused_by_emitter_not_stored_dead():
    r = compile_yaml(_playbook("Blocked decision", BLOCKED_DECISION), DB)
    assert not r.ok, "probe-13 shape must be blocked at compile"
    assert r.fsr_json is None
    with pytest.raises(UnboundStepError, match="no resolved step type"):
        emit(r.ir)


def test_resolve_step_types_makes_blocked_playbook_emittable_with_live_trigger():
    _, coll = _blocked_ir()
    resolve_step_types(coll, DB)
    fsr_json = emit(coll)
    steps = _steps_by_name(fsr_json)
    trigger = steps["trigger"]
    assert trigger["stepType"], "trigger must carry its real step type after binding"
    assert trigger["arguments"], "trigger must carry arguments after binding"
    for name, step in steps.items():
        assert step["stepType"], f"step {name!r} still unbound after resolve_step_types"
