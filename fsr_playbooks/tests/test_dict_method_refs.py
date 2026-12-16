"""Uncalled dict-method names (`.items`, `.keys`, ...) are compiled to key lookups, with a warning.

Live basis (FortiSOAR 8.0.1, Microsoft Graph sample "Graph Paginated User Listing"):
`{{ vars.steps.Paged_Listing_All.data.items }}` stored "<built-in method items of dict object>"
while 4 users came back; `data["items"]` stored the 4 user objects.
"""
from __future__ import annotations

import json

import pytest

from fsr_playbooks._db import default_db_path
from fsr_playbooks.compiler import compile_yaml
from fsr_playbooks.compiler.dict_method_refs import DICT_METHODS, _rewrite_string


def _pb(ref: str) -> str:
    return f"""collection: Dict Method Refs
visible: true
playbooks:
  - name: Dict Method Probe
    steps:
      - name: Start
        type: start
        next: Get
      - name: Get
        type: connector
        connector: cyops_utilities
        operation: get_macro_list
        config: ""
        params: {{}}
        next: Read
      - name: Read
        type: set_variable
        vars:
          out: {json.dumps(ref)}
        next: Done
      - name: Done
        type: end
"""


def _rw(text: str) -> tuple[str, list]:
    fixes: list = []
    return _rewrite_string(text, "s", fixes), fixes


@pytest.mark.parametrize("name", DICT_METHODS)
def test_every_dict_method_uncalled_becomes_a_key(name):
    out, fixes = _rw(f"{{{{ vars.steps.Get.data.{name} }}}}")
    assert out == f'{{{{ vars.steps.Get.data["{name}"] }}}}'
    assert len(fixes) == 1 and fixes[0].severity == "warning"


@pytest.mark.parametrize("text, want", [
    ("{% for u in vars.steps.Get.data.items %}{{ u.id }}{% endfor %}",
     '{% for u in vars.steps.Get.data["items"] %}{{ u.id }}{% endfor %}'),
    ("{{ vars.steps.Get.data.items | length }}", '{{ vars.steps.Get.data["items"] | length }}'),
    ("{{ vars.steps.Get['data'].items }}", '{{ vars.steps.Get[\'data\']["items"] }}'),
    ("{{ item.values }}", '{{ item["values"] }}'),
    ("{{ vars.rows.keys }}", '{{ vars.rows["keys"] }}'),
])
def test_rewrites_in_context(text, want):
    assert _rw(text)[0] == want


@pytest.mark.parametrize("text", [
    "{% for k, v in vars.steps.Get.data.items() %}{{ k }}{% endfor %}",  # called: the method is meant
    "{{ vars.steps.Get.data.get('x', '') }}",
    "{{ vars.steps.Get.data.items ( ) }}",
    "{{ vars.name.upper() }}",            # other types' methods are never touched
    "{{ vars.steps.Get.data.count }}",    # not a dict method: a dict has no .count
    "{{ vars.items | length }}",          # FSR's own runtime key
    "{{ vars.steps.Get.data.itemsList }}",  # longer name, not the method
    "{{ vars.steps.Get.data['items'] }}",
    "plain text mentions data.items outside Jinja",
])
def test_left_alone(text):
    out, fixes = _rw(text)
    assert out == text and not fixes


def test_compile_ships_the_key_lookup_and_warns():
    res = compile_yaml(_pb("{{ vars.steps.Get.data.items }}"), default_db_path())
    assert res.ok, [e.message for e in res.errors if e.severity != "warning"]
    blob = json.dumps(res.fsr_json)
    assert 'vars.steps.Get.data[\\"items\\"]' in blob
    assert "data.items" not in blob
    warns = [e for e in res.errors if e.severity == "warning" and "dict METHOD" in e.message]
    assert len(warns) == 1 and "rewrote" in warns[0].message


def test_compile_keeps_a_called_method():
    res = compile_yaml(_pb("{{ vars.steps.Get.data.items() | list }}"), default_db_path())
    assert res.ok
    assert "data.items()" in json.dumps(res.fsr_json)
