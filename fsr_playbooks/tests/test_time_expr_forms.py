"""Date/time Jinja forms on FortiSOAR 8.0.1.

Live (box probe, set_variable steps): ``{{ now() }}`` fails with CS-WF-5 (undefined); the call form
``arrow...timestamp()`` fails with ``'int' object is not callable``; ``arrow...int_timestamp``,
``'%s' | strftime`` and ``arrow.utcnow().format(...)`` all render. The compiler must reject the
first, coerce the second to the property form with a warning, and leave the verified forms alone.
"""
import json

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml

DB = default_db_path()


def _playbook(expr: str) -> str:
    return (
        "collection: Time Expr Probe\n"
        "playbooks:\n"
        "  - name: Time Expr Probe\n"
        "    steps:\n"
        "      - name: Start\n"
        "        type: start\n"
        "        requires_record: false\n"
        "        next: Capture\n"
        "      - name: Capture\n"
        "        type: set_variable\n"
        "        vars:\n"
        f"          window_start: \"{expr}\"\n"
        "        next: End\n"
        "      - name: End\n"
        "        type: end\n"
    )


def test_now_call_is_a_required_fix():
    cres = compile_yaml(_playbook("{{ now() }}"), DB)
    blocking = [e for e in cres.errors if e.severity != "warning"]
    assert not cres.ok
    assert any("now()" in e.message and "undefined" in e.message for e in blocking), [e.message for e in cres.errors]
    hint = " ".join(filter(None, (getattr(e, "suggestion", "") for e in blocking)))
    assert "int_timestamp" in hint and "strftime" in hint


def test_timestamp_call_is_coerced_to_the_property_with_a_warning():
    cres = compile_yaml(_playbook("{{ arrow.utcnow().shift(hours=-1).timestamp() }}"), DB)
    assert cres.ok, [e.message for e in cres.errors]
    rendered = json.dumps(cres.compiled_json())
    assert "timestamp()" not in rendered
    assert "int_timestamp" in rendered
    warns = [e for e in cres.errors if e.severity == "warning" and "int_timestamp" in e.message]
    assert warns, [e.message for e in cres.errors]


@pytest.mark.parametrize("expr", [
    "{{ arrow.utcnow().shift(hours=-1).int_timestamp }}",
    "{{ '%s' | strftime }}",
    "{{ arrow.utcnow().format('YYYY-MM-DDTHH:mm:ss') }}",
    "{{ arrow.utcnow().shift(hours=-1).isoformat() }}",
])
def test_verified_forms_compile_clean(expr):
    cres = compile_yaml(_playbook(expr), DB)
    assert cres.ok, [e.message for e in cres.errors]
    assert not [e for e in cres.errors if "timestamp" in e.message or "now()" in e.message]
