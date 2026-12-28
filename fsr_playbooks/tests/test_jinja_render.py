

def test_loop_is_defined_inside_a_for_block_only():
    from fsr_playbooks.compiler.jinja_render import find_undefined_bare_names as f
    assert f("{% for x in vars.a %}{% set i = loop.index0 %}{{ x }}{% endfor %}") == []
    assert f("{% for x in vars.a %}{{ loop.first }}{% else %}{{ 1 }}{% endfor %}") == []
    assert [n for n, _ in f("{{ loop.index }}")] == ["loop"]
    assert [n for n, _ in f("{% for x in vars.a %}{% endfor %}{{ loop.index }}")] == ["loop"]
