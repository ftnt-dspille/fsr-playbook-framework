"""Jinja test names are checked against the box's own test registry.

FortiSOAR's workflow engine registers only stock Jinja2 tests. Ansible's tests
(match, search, regex, ...) sat in the local catalog, so `v is match('...')`
compiled clean and the step died at render on the box ("No test named 'match'
found"; live-verified on 8.0). A test named as a string argument to
select/reject/selectattr/rejectattr was never checked at all.
"""
from __future__ import annotations

import pytest

from fsr_playbooks.compiler import jinja_checks as j

pytestmark = pytest.mark.skipif(not j._LIVE_TESTS, reason="packaged DB carries no jinja_tests registry")


def _errors(template: str) -> list[str]:
    return [f["message"] for f in j.check_jinja({"x": template}, step_id="s", path="p")
            if f.get("severity") == "error"]


@pytest.mark.parametrize("template", [
    "{{ 'a' is match('a') }}",
    "{{ 'a' is search('a') }}",
    "{{ ['a'] | select('match', 'a') | list }}",
    "{{ ['a'] | reject('regex', 'a') | list }}",
    "{{ [{'k': 'a'}] | selectattr('k', 'match', 'a') | list }}",
    "{{ [{'k': 'a'}] | rejectattr('k', 'search', 'a') | list }}",
])
def test_a_test_the_box_does_not_register_is_an_error(template):
    errs = _errors(template)
    assert errs and "fails at render time on the box" in errs[0]


@pytest.mark.parametrize("template", [
    "{{ 'a' is defined }}",
    "{{ x is mapping }}",
    "{{ ['a'] | select('equalto', 'a') | list }}",
    "{{ ['a'] | select('in', ['a']) | list }}",
    "{{ [{'k': 1}] | selectattr('k', 'gt', 0) | list }}",
    "{{ [{'k': 1}] | selectattr('k') | list }}",
    "{{ ['a', ''] | select | list }}",
    "{{ 'abc' | regex_search('b') }}",
])
def test_registered_tests_and_plain_filters_pass(template):
    assert _errors(template) == []
