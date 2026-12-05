"""`op: isnull, value: false` must reach the box as the text "false".

Live, 8.0.1: a start_on_create filter with a boolean false (YAML `value: false`) was
published, active, and matched the record, yet never ran; the same filter with the text
"false" fired on every new alert. The compiler now emits the text form."""
import pytest

from fsr_playbooks.compiler.typed_args.trigger import expand_when


def _filters(op, value):
    errs = []
    out = expand_when({"logic": "AND", "filters": [{"field": "sourceIp", "op": op, "value": value}]},
                      "start_on_create", "steps[0]", errs)
    return out["filters"][0], errs


@pytest.mark.parametrize("value, wire", [(False, "false"), (True, "true")])
def test_isnull_boolean_is_emitted_as_text(value, wire):
    leaf, errs = _filters("isnull", value)
    assert leaf["operator"] == "isnull"
    assert leaf["value"] == wire
    assert not [e for e in errs if e.severity != "warning"]


def test_isnull_text_is_left_alone():
    leaf, _ = _filters("isnull", "false")
    assert leaf["value"] == "false"
