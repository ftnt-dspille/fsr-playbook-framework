"""`vars.inputs.<name>` on a trigger that declares `<name>` is rewritten to `vars.input.params.<name>`.

Live evidence (lab box, one probe playbook, three starts): a run started with `inputs=` filled
`vars.inputs.marker` and left `vars.input.params.marker` null; a run started with the trigger's own
values, and a parent playbook's call, filled `vars.input.params.marker`. Declared inputs therefore
compile to the form every start path fills. An undeclared `vars.inputs.<name>` is flagged, not rewritten.
"""
from __future__ import annotations

from pathlib import Path

from fsr_playbooks.compiler.pipeline import compile_yaml

_DB = Path(__file__).resolve().parents[1] / "_data" / "fsr_reference.db"

_YAML = """collection: Probe
visible: true
playbooks:
  - name: Probe
    parameters: [marker]
    steps:
      - name: Start
        type: start
        module: alerts
        requires_record: false
        inputVariables:
          - marker
        next: Capture
      - name: Capture
        type: set_variable
        vars:
          from_inputs: "{{ vars.inputs.marker }}"
          from_params: "{{ vars.input.params.marker }}"
        next: Done
      - name: Done
        type: end
"""


def _warnings(text: str) -> list[str]:
    return [w.message for w in compile_yaml(text, _DB).warnings]


def test_declared_inputs_read_is_rewritten_to_params_and_warned():
    res = compile_yaml(_YAML, _DB)
    msgs = [w.message for w in res.warnings]
    assert any("`vars.inputs.marker` rewritten to `vars.input.params.marker`" in m for m in msgs), msgs
    assert res.ok, [e.message for e in res.errors]


def test_undeclared_inputs_read_is_flagged_and_names_the_declaration():
    text = _YAML.replace("        inputVariables:\n          - marker\n", "").replace(
        "    parameters: [marker]\n", "").replace("{{ vars.input.params.marker }}", "x")
    msgs = _warnings(text)
    assert any("`vars.inputs.marker` is filled only by a run started with inputs=" in m for m in msgs), msgs


_PARAMS_ONLY = """collection: Probe
visible: true
playbooks:
  - name: Probe
    parameters: [marker]
    steps:
      - name: Start
        type: start
        next: Capture
      - name: Capture
        type: set_variable
        vars:
          from_inputs: "{{ vars.inputs.marker }}"
          from_params: "{{ vars.input.params.marker }}"
        next: Done
      - name: Done
        type: end
"""


def test_a_name_under_parameters_only_is_flagged_not_rewritten():
    """Live: parameters-only leaves vars.input.params.<n> and vars.inputs.<n> empty; vars.<n> holds it."""
    result = compile_yaml(_PARAMS_ONLY, _DB)
    msgs = [e.message for e in result.errors if getattr(e, "severity", "") == "warning"]
    assert any("listed under parameters: only" in m for m in msgs)
    assert not any("rewritten to" in m for m in msgs)


def test_a_module_start_still_rewrites():
    msgs = [e.message for e in compile_yaml(_YAML, _DB).errors if getattr(e, "severity", "") == "warning"]
    assert any("rewritten to" in m for m in msgs)
    assert not any("listed under parameters: only" in m for m in msgs)
