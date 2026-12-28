"""#225: downstream reads checked against a live probe's result shape.

verify_playbook with live_probe=True runs each safe connector step once and checks the
`vars.steps.<step>.data.<path>` reads of later steps against the probed payload:

* a key the populated probed object lacks is an error, with a did-you-mean (typed walker);
* a read that continues past a null, an empty list or an empty object, or a probe that
  failed, is a warning (`probe_unverified_read`), because the sample cannot settle it.

`run_op` and the op-safety lookup are patched, so nothing here reaches a box.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fsr_playbooks.compiler.grounded_shapes import (
    shape_from_inferred,
    step_envelope_from_inferred,
)
from fsr_playbooks.compiler.jinja_traps import _read_segments
from fsr_playbooks.mcp_server import tools_execution, tools_verify

_FIX = Path(__file__).resolve().parent / "fixtures" / "slips" / "17r_result_key_absent_readback.yaml"
_PB = "FSRPB Probe 17r Result Key Absent Readback"
_READ = "data.root.itme"


def _yaml(read: str) -> str:
    return _FIX.read_text().replace(_READ, read)


class _Box:
    """A fake run_op: one answer for xml_to_dictionary, and a record of every call."""

    def __init__(self, monkeypatch, *, output: Any = None, ok: bool = True,
                 safety: str = "safe"):
        self.calls: list[str] = []
        self._output = {"root": {"item": "str"}} if output is None else output
        self._ok = ok

        def run_op(connector, op, params=None, confirm=False, **_kw):
            self.calls.append(f"{connector}.{op}")
            if not self._ok:
                return {"ok": False, "code": "execution_failed"}
            return {"ok": True, "data": {}, "output_shape": self._output}

        monkeypatch.setattr(tools_execution, "run_op", run_op)
        monkeypatch.setattr(tools_verify, "_op_safety_fn",
                            lambda: (lambda c, o: safety))


def _verify(text: str, live: bool = True) -> dict:
    return tools_verify.verify_playbook(yaml_text=text, playbook=_PB, live_probe=live)


def _codes(findings: list[dict], severity: str) -> list[dict]:
    return [f for f in findings if f["severity"] == severity]


def _typo_errors(result: dict) -> list[dict]:
    return [f for f in result["required_fixes"]
            if f["code"] == "missing_field_on_step_output" and "did you mean" in f["message"].lower()]


def _unverified(result: dict) -> list[dict]:
    return [w for w in result["warnings"] if w["code"] == "probe_unverified_read"]


# --- the converter ----------------------------------------------------------------------

def test_inferred_scalars_map_to_walker_scalars():
    assert shape_from_inferred("str") == {"kind": "scalar", "type": "string"}
    assert shape_from_inferred("int") == {"kind": "scalar", "type": "integer"}
    assert shape_from_inferred("bool") == {"kind": "scalar", "type": "boolean"}


def test_inferred_null_empty_and_collapsed_are_unknown_not_closed():
    assert shape_from_inferred("null")["kind"] == "unknown"
    assert shape_from_inferred([])["item"]["kind"] == "unknown"
    collapsed = {"a": "str", "__repeated__": {"keys": 40, "all_same_shape": True}}
    assert shape_from_inferred(collapsed)["kind"] == "unknown"


def test_step_envelope_puts_the_payload_under_data():
    env = step_envelope_from_inferred({"root": {"item": "str"}})
    assert env["kind"] == "object"
    assert env["keys"]["data"]["keys"]["root"]["keys"]["item"] == {"kind": "scalar", "type": "string"}


def test_read_segments_accepts_dotted_and_bracket_forms():
    assert _read_segments(".data.root.item") == ["data", "root", "item"]
    assert _read_segments(".data['root'][\"item\"]") == ["data", "root", "item"]
    assert _read_segments(".data.items[0].name") == ["data", "items", 0, "name"]


# --- positive: a missing key in a populated probed object --------------------------------

def test_misspelled_key_of_a_probed_op_is_an_error_with_did_you_mean(monkeypatch):
    box = _Box(monkeypatch)
    res = _verify(_yaml(_READ))
    assert box.calls == ["cyops_utilities.xml_to_dictionary"]
    hits = _typo_errors(res)
    assert len(hits) == 1
    assert "'item'" in hits[0]["message"]
    assert res["ready_to_push"] is False


def test_bracket_form_misspelling_is_caught_too(monkeypatch):
    _Box(monkeypatch)
    res = _verify(_yaml('data["root"]["itme"]'))
    assert any("'item'" in f["message"] for f in _typo_errors(res))


def test_correct_key_is_clean(monkeypatch):
    _Box(monkeypatch)
    res = _verify(_yaml("data.root.item"))
    assert _typo_errors(res) == []
    assert _unverified(res) == []
    assert res["ready_to_push"] is True


# --- positive: reads the sample cannot settle are warnings -------------------------------

def test_read_past_an_empty_list_warns(monkeypatch):
    _Box(monkeypatch, output={"root": {"item": []}})
    res = _verify(_yaml("data.root.item[0].name"))
    hits = _unverified(res)
    assert len(hits) == 1
    assert hits[0]["severity"] == "warning"
    assert "an empty list at data.root.item" in hits[0]["message"]
    assert res["ready_to_push"] is True


def test_read_past_a_null_warns(monkeypatch):
    _Box(monkeypatch, output={"root": {"item": "null"}})
    res = _verify(_yaml("data.root.item.name"))
    hits = _unverified(res)
    assert len(hits) == 1
    assert "null at data.root.item" in hits[0]["message"]
    assert hits[0]["severity"] == "warning"
    assert _typo_errors(res) == []


def test_read_past_an_empty_object_warns(monkeypatch):
    _Box(monkeypatch, output={"root": {}})
    res = _verify(_yaml("data.root.item"))
    hits = _unverified(res)
    assert hits and "an empty object at data.root" in hits[0]["message"]


def test_failed_probe_warns_with_its_reason(monkeypatch):
    _Box(monkeypatch, ok=False)
    res = _verify(_yaml("data.root.item"))
    hits = _unverified(res)
    assert len(hits) == 1
    assert "run_op execution_failed" in hits[0]["message"]
    assert hits[0]["severity"] == "warning"
    assert _typo_errors(res) == []


# --- negative: what must not be probed, or flagged -------------------------------------

def test_live_probe_off_runs_nothing_and_flags_nothing_new(monkeypatch):
    box = _Box(monkeypatch)
    res = _verify(_yaml(_READ), live=False)
    assert box.calls == []
    assert _typo_errors(res) == []
    assert _unverified(res) == []


def test_unsafe_op_is_never_probed(monkeypatch):
    box = _Box(monkeypatch, safety="unsafe")
    res = _verify(_yaml(_READ))
    assert box.calls == []
    assert _unverified(res) == []


def test_unknown_safety_is_never_probed(monkeypatch):
    box = _Box(monkeypatch, safety="unknown")
    _verify(_yaml(_READ))
    assert box.calls == []


def test_read_that_ends_on_a_null_is_not_a_gap(monkeypatch):
    _Box(monkeypatch, output={"root": {"item": "null"}})
    res = _verify(_yaml("data.root.item"))
    assert _unverified(res) == []


def test_collapsed_homogeneous_map_is_not_checked_key_by_key(monkeypatch):
    collapsed = {"root": {"item": {"entry": "str",
                                   "__repeated__": {"keys": 40, "all_same_shape": True}}}}
    _Box(monkeypatch, output=collapsed)
    res = _verify(_yaml("data.root.item.engine_99"))
    assert _typo_errors(res) == []
    assert _unverified(res) == []
