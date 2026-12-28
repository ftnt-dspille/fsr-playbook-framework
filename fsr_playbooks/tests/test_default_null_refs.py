"""`| default(x) | <None-unsafe filter>` compiles to `default(x, true)`, with a warning.

Live basis (FortiSOAR 8.0.1 Jinja engine, step data {"tags": null}):
`tags | default([]) | length` -> "object of type 'NoneType' has no len()";
`tags | default([], true) | length` -> 0.
"""
from __future__ import annotations

import json

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.default_null_refs import _rewrite_string


def _rw(text: str):
    fixes: list = []
    return _rewrite_string(text, "s", fixes), fixes


@pytest.mark.parametrize("text, want", [
    ("{{ x | default([]) | length }}", "{{ x | default([], true) | length }}"),
    ("{{ x | default('') | truncate(20) }}", "{{ x | default('', true) | truncate(20) }}"),
    ('{{ x | default("n/a") | join(",") }}', '{{ x | default("n/a", true) | join(",") }}'),
    ("{{ x | d([]) | first }}", "{{ x | d([], true) | first }}"),
    ("{{ x | default({}) | list }}", "{{ x | default({}, true) | list }}"),
    ("{% for t in x | default([]) | sort %}{{ t }}{% endfor %}",
     "{% for t in x | default([], true) | sort %}{{ t }}{% endfor %}"),
    ("{{ x|default([])|length }}", "{{ x|default([], true)|length }}"),
])
def test_rewritten(text, want):
    out, fixes = _rw(text)
    assert out == want
    assert len(fixes) == 1 and fixes[0].severity == "warning"


@pytest.mark.parametrize("text", [
    "{{ x | default([], true) | length }}",          # flag already there
    "{{ x | default([], boolean=true) | length }}",
    "{{ x | default('') }}",                          # no None-unsafe filter after it
    "{{ x | default(0) | int }}",                     # int handles None
    "{{ x | default('') | lower }}",                  # string filters stringify None
    "{{ x | default(vars.other) | length }}",         # bare token is fine...
    "{{ x | default(foo(1, 2)) | length }}",          # ...but a call argument is left alone
    "x | default([]) | length outside Jinja",
])
def test_left_alone(text):
    out, fixes = _rw(text)
    if text == "{{ x | default(vars.other) | length }}":
        assert out == "{{ x | default(vars.other, true) | length }}" and len(fixes) == 1
    else:
        assert out == text and not fixes


def _pb(ref: str) -> str:
    return f"""collection: Default Null
visible: true
playbooks:
  - name: Default Null Probe
    steps:
      - name: Start
        type: start
        next: Read
      - name: Read
        type: set_variable
        vars:
          out: {json.dumps(ref)}
        next: Done
      - name: Done
        type: end
"""


def test_compile_ships_the_flag_and_warns():
    res = compile_yaml(_pb("{{ vars.input.records[0].tags | default([]) | length }}"), default_db_path())
    assert res.ok, [e.message for e in res.errors if e.severity != "warning"]
    blob = json.dumps(res.fsr_json)
    assert "default([], true) | length" in blob
    assert any("rewrote" in e.message and "default" in e.message for e in res.errors)
