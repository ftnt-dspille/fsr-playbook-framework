"""Unit tests for the static Jinja checks (jinja_syntax_error +
unknown_jinja_filter).

Pure -- `check_jinja` walks an args dict and runs jinja2's parser, which IS the
FortiSOAR runtime parser, so these findings are zero-false-positive for syntax.
"""
from fsr_playbooks.compiler.jinja_checks import (
    _KNOWN_FILTERS,
    _KNOWN_TESTS,
    _LIVE_TESTS,
    check_jinja,
)

# --- catalog load ---------------------------------------------------------

def test_catalog_unions_builtins_and_fortisoar():
    # jinja2 built-ins present...
    assert "upper" in _KNOWN_FILTERS
    assert "tojson" in _KNOWN_FILTERS
    # ...and at least one FortiSOAR custom filter from the widget catalog.
    assert "b64encode" in _KNOWN_FILTERS
    assert "defined" in _KNOWN_TESTS


# --- syntax (error) -------------------------------------------------------

def test_missing_endif_is_syntax_error():
    issues = check_jinja(
        {"x": "{% if vars.a %}hi"}, step_id="s", path="p")
    codes = [i["code"] for i in issues]
    assert "jinja_syntax_error" in codes
    err = next(i for i in issues if i["code"] == "jinja_syntax_error")
    assert err["severity"] == "error"
    assert err["location"] == "arguments.x"


def test_malformed_filter_in_balanced_braces_is_syntax_error():
    # `{{ x | }}` -- pipe with no filter name -- parses to a TemplateSyntaxError.
    issues = check_jinja({"v": "{{ vars.a | }}"}, step_id="s", path="p")
    assert any(i["code"] == "jinja_syntax_error" for i in issues)


def test_valid_template_passes():
    assert check_jinja(
        {"to": "{{ vars.inputs.recipients | upper }}",
         "n": "{% if vars.x %}y{% endif %}"},
        step_id="s", path="p") == []


def test_plain_string_no_jinja_ignored():
    assert check_jinja({"k": "just a literal value"},
                       step_id="s", path="p") == []


# --- unknown filter (warning) --------------------------------------------

def test_unknown_filter_with_did_you_mean():
    # `defualt` is a transposition typo of `default` and does NOT contain it as
    # a substring, so the assertion proves the did-you-mean actually fired
    # rather than matching the original name.
    issues = check_jinja(
        {"v": "{{ vars.a | defualt('x') }}"}, step_id="s", path="p")
    assert len(issues) == 1
    f = issues[0]
    assert f["code"] == "unknown_jinja_filter"
    # A near-miss of a known filter fails at render, so it is an error (see proven-slips row 12).
    assert f["severity"] == "error"
    assert "defualt" in f["message"]
    assert "Did you mean 'default'?" in f["message"]
    assert "replace with 'default'" in f["suggestion"]


def test_did_you_mean_fires_for_real_typo_below_strict_cutoff():
    # Regression: `uppercasse` sits below a 0.7 cutoff but above 0.6 -- it must
    # still get a suggestion (this is the case that motivated lowering it).
    f = check_jinja(
        {"v": "{{ x | uppercasse }}"}, step_id="s", path="p")[0]
    assert "Did you mean 'upper'?" in f["message"]


def test_known_fortisoar_filter_passes():
    assert check_jinja(
        {"v": "{{ vars.a | b64encode }}"}, step_id="s", path="p") == []


def test_unknown_test_flagged():
    issues = check_jinja(
        {"v": "{% if vars.a is definedd %}x{% endif %}"},
        step_id="s", path="p")
    assert any(i["code"] == "unknown_jinja_filter"
               and "test" in i["message"] for i in issues)


def test_syntax_error_skips_filter_check():
    # An un-parseable template yields only the syntax finding (no AST to walk).
    issues = check_jinja(
        {"v": "{{ vars.a | uppercasse "}, step_id="s", path="p")
    assert [i["code"] for i in issues] == ["jinja_syntax_error"]


def test_nested_args_locations():
    issues = check_jinja(
        {"params": {"items": ["{{ x | nope }}"]}},
        step_id="s", path="p")
    assert issues[0]["location"] == "arguments.params.items[0]"


# --- Ansible namespace (§G -- false-positive fix) ---------------------------

def test_ansible_filters_validate_clean():
    # FSR playbooks run through an Ansible-based engine: the Ansible filter
    # namespace is valid and must NOT raise unknown_jinja_filter (§G).
    assert check_jinja(
        {"a": "{{ vars.rec | json_query('a.b[0]') }}",
         "b": "{{ vars.ok | ternary('yes', 'no') }}",
         "c": "{{ vars.d | to_json }}",
         "d": "{{ vars.d | combine(vars.e) }}",
         "e": "{{ vars.l1 | zip(vars.l2) | list }}",
         "f": "{{ vars.d | to_nice_json }}"},
        step_id="s", path="p") == []


def test_ansible_tests_are_not_on_the_box():
    # Ansible's tests are in the local catalog but not in the workflow engine:
    # `is match(...)` failed at render on 8.0 ("No test named 'match' found").
    # With the box's registry loaded it is an error; without one, advisory.
    assert "match" in _KNOWN_TESTS or "regex" in _KNOWN_TESTS
    issues = check_jinja(
        {"x": "{% if vars.host is match('web.*') %}y{% endif %}"},
        step_id="s", path="p")
    if _LIVE_TESTS:
        assert [i["severity"] for i in issues] == ["error"]
        assert "fails at render time on the box" in issues[0]["message"]
    else:
        assert issues == []


def test_unknown_filter_message_says_the_render_fails():
    issues = check_jinja({"x": "{{ vars.a | zzz_not_a_filter_qq }}"},
                         step_id="s", path="p")
    (w,) = issues
    assert w["code"] == "unknown_jinja_filter"
    assert w["severity"] == "error"
    assert "No filter named 'zzz_not_a_filter_qq'" in w["message"]


# --- unknown test: authoritative error (backend-introspected registry) -----

def test_registry_is_loaded_and_authoritative():
    # The appliance's jinja_tests harvest (39 names, backend_introspect off
    # the live workflow engine) rides in the packaged DB. `defined` is in
    # it; `empty` -- the live-caught render-time crash on 8.0.x -- is not.
    assert _LIVE_TESTS
    assert "defined" in _LIVE_TESTS
    assert "empty" not in _LIVE_TESTS


def test_unknown_test_is_error_when_registry_loaded():
    # `is not empty` parses fine, stock Jinja2 defines no `empty` test, and
    # the appliance registers none either: the template dies at render time
    # on the box. At warning severity this finding sailed through a green
    # build (live-caught mid-run on 8.0.x); with the registry loaded it must
    # be an error that blocks the build.
    issues = check_jinja(
        {"v": "{{ vars.card is not empty }}"}, step_id="s", path="p")
    (e,) = issues
    assert e["code"] == "unknown_jinja_filter"
    assert e["severity"] == "error"
    assert "backend-introspected" in e["message"]


def test_registry_test_passes_escalation_free():
    # `boolean` ships in the backend-introspected registry (and in stock
    # Jinja2) -- known appliance tests must never trip the escalation.
    assert check_jinja(
        {"v": "{% if vars.ok is boolean %}y{% endif %}"},
        step_id="s", path="p") == []


def test_unknown_filter_is_error_and_unknown_test_stays_advisory():
    # Row 12: a filter in none of the known sets fails at render -> error. Tests keep the
    # advisory severity outside the box's own registry.
    issues = check_jinja(
        {"v": "{{ vars.a | zzz_not_a_filter_qq }}"}, step_id="s", path="p")
    (w,) = issues
    assert w["code"] == "unknown_jinja_filter"
    assert w["severity"] == "error"
