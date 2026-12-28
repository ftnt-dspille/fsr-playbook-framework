"""Every `_FRIENDLY_FORMS[*]['example']` in mcp_server must compile clean.

Locks in the contract that get_step_type's authoring example is
something the validator actually accepts. Drift between the friendly
form and the resolver is the original cause of the d5fdb378 bad-syntax
session: the example taught a step-level `branches:` dict on
manual_input/decision that the parser hard-errors on.
"""
from __future__ import annotations

import re

import yaml

from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.mcp_server import _FRIENDLY_FORMS

# Friendly forms that document a non-trigger step type. We synthesize a
# Start → <step> → End scaffold; trigger / terminator types are exercised
# elsewhere and don't fit this scaffold.
_TRIGGER_LIKE = {"start", "start_on_create", "start_on_update",
                 "start_on_delete", "api_endpoint"}
_TERMINATOR_LIKE = {"end", "stop"}
_NEEDS_TARGET = {"workflow_reference"}  # references another playbook


def _scaffold(example: dict) -> str:
    """Wrap a friendly-form example in a minimal compilable playbook."""
    # The example may carry step-level keys (options:, conditions:,
    # next:, …) alongside arguments -- preserve them verbatim. The parser
    # recognizes step-level options/conditions/vars/next/branches.
    # Phase G: hoist `arguments:` contents to step level.
    middle = dict(example)
    if "arguments" in middle and isinstance(middle["arguments"], dict):
        for k, v in middle.pop("arguments").items():
            middle.setdefault(k, v)
    middle.setdefault("name", "Middle")
    middle_name = middle["name"]
    stype = example.get("type")
    if stype not in {"decision", "manual_input"}:
        middle.setdefault("next", "End")

    # Declare any vars.input.params.<name> the example references, so the
    # undeclared-param compile rule (the trigger must materialize each
    # referenced input) doesn't flag the example's illustrative refs.
    params = sorted(set(
        re.findall(r"vars\.input\.params\.([A-Za-z_][A-Za-z0-9_]*)",
                   yaml.safe_dump(middle))
    ))
    # A decision reads its illustrative variable (`vars.score`) that no step sets here:
    # declare it as a playbook parameter, as the params above, so it is not undefined.
    if stype == "decision":
        for name in re.findall(r"vars\.([A-Za-z_][A-Za-z0-9_]*)", yaml.safe_dump(middle)):
            if name not in {"input", "steps", "item"}:
                params.append(name)
        params = sorted(set(params))

    pb = {
        "collection": "T",
        "playbooks": [
            {
                "name": "P",
                "is_active": False,
                "parameters": params,
                "steps": [
                    {"type": "start", "name": "Start", "next": middle_name},
                    middle,
                    {"type": "end", "name": "End"},
                ],
            }
        ],
    }
    # If the example is decision/manual_input, ensure all referenced
    # next-targets resolve to End (avoid synthesizing extra steps).
    if stype == "decision":
        for c in middle.get("conditions", []) or []:
            if isinstance(c, dict):
                c["next"] = "End"
    if stype == "manual_input":
        for o in middle.get("options", []) or []:
            if isinstance(o, dict):
                o["next"] = "End"

    return yaml.safe_dump(pb, sort_keys=False)


def test_every_friendly_form_example_compiles_clean(db_path):
    failures: list[str] = []
    for short, entry in _FRIENDLY_FORMS.items():
        example = entry.get("example")
        if not example or short in _TRIGGER_LIKE | _TERMINATOR_LIKE | _NEEDS_TARGET:
            continue
        text = _scaffold(example)
        result = compile_yaml(text, db_path)
        errs = [e for e in (result.errors or [])
                if getattr(e, "severity", "error") != "warning"]
        if errs:
            msgs = "\n".join(f"  {e.code} {e.path}: {e.message}" for e in errs)
            failures.append(
                f"\n{short} friendly-form example fails to compile:\n{msgs}"
            )
    assert not failures, (
        "Friendly-form examples must validate cleanly so get_step_type "
        "responses are copy-pasteable:" + "".join(failures)
    )
